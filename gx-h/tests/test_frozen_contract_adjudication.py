"""Exercise a registered CPU reader through binding, settlement, brief, close and both exports."""
import hashlib
import json
import shutil
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import manifest, research_report, upgrade_flags, v6_decisions, v6_goal, v6_jobs, v6_native
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_track25_consensus_families import cohort, criteria
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports
from tests.test_wave3_integrated_upgrade import _attach_run_flags


class FrozenClaims(unittest.TestCase):
    def dispatch(self, claims, *, bond=None, pose="MET", legacy=False, multiple=False):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        package = shutil.copytree(series.FIXTURE, work / "package")
        method = "fixture-macrocycle-closure@1" if bond is not None else series.METHOD
        roles = ("target_spec", "evaluation_criteria") if bond is not None else ("readings", "split")
        plugin = package / "gx_plugin.json"
        decl = json.loads(plugin.read_bytes())
        decl["extensions"].append({"id": "contract", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(decl))
        contract = dict(version="fixture.adjudication/1", criteria_role=roles[1], target_role=roles[0],
                        required_claims=claims)
        (package / "plugin.py").write_text(
            f"def contract(capability):\n    return {contract!r}\n"
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            f'    ctx.goal_methods.register("{method}", science_contract=contract)\n')
        specpath = package / "series.json"
        spec = json.loads(specpath.read_bytes())
        spec["manifest"].update(capability_id=method.partition("@")[0])
        spec["manifest"]["entry"]["argv_template"][-2:] = ["{in." + role + "}" for role in roles] + ["{out.dir}"]
        header = "import hashlib, json, sys\nfrom pathlib import Path\ntarget, rule, out = map(Path, sys.argv[1:])\n"
        if bond is not None:
            target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
                      "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                      "design_constraints": {"chemistry": "head_to_tail_amide"}}
            rule = criteria(1, False, direct=False)
            rule["target_spec_sha256"] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
            rule["dimensions"]["geometry"].update(required=True, closure_required=True, chemistry="head_to_tail_amide",
                                                   bond_range_angstrom=[1.28, 1.38])
            spec["manifest"]["outputs"] = [
                {"name": name, "kind": f"file:{kind}", "media_type": media, "required": True,
                 "nature": "model_prediction", "source_roles": list(roles)}
                for name, kind, media in (("model.cif", "cif_structure", "chemical/x-cif"),
                                          ("candidate-cohort.json", "gx_candidate_cohort", "application/json"))]
            spec["manifest"]["outputs"].append({"name": "qc.json", "kind": "file:reader_check", "media_type": "application/json",
                "required": True, "nature": "analysis", "source_roles": list(roles)})
            coord = TWO_CHAINS.replace("1.346 3 1", f"{bond} 3 1")
            doc = cohort("AG", 1, None, pose)
            if multiple:
                doc["candidates"].extend(cohort("AG", 2, None, pose)["candidates"])
            script = ("def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()\n"
                      f'coords = out / "model.cif"\ncoords.write_text({coord!r})\ndoc = {doc!r}\n'
                      'c = doc["candidates"][0]\n'
                      'c.update(sequence="AG",structure={"artifact_ref":"model.cif","sha256":sha(coords),"format":"mmcif"})\n'
                      'doc["evaluation_criteria_sha256"] = sha(rule)\n'
                      'c["evaluation_lineage"].update(evaluation_criteria_sha256=sha(rule),target_spec_sha256=sha(target))\n'
                      'for other in doc["candidates"][1:]:\n'
                      '    other.update(sequence="AG",structure=c["structure"])\n'
                      '    other["evaluation_lineage"].update(evaluation_criteria_sha256=sha(rule),target_spec_sha256=sha(target))\n'
                      '(out / "candidate-cohort.json").write_text(json.dumps(doc))\n'
                      'scope = {"candidate":"AG", "conformer_structure_sha256":sha(coords)}\n'
                      '(out / "qc.json").write_text(json.dumps({"accepted":False, "scope":scope}))\n')
        else:
            target, rule = {"split_identity": False, "leakage_detected": False, "scalar": 1.33,
                            "typed": {"value": 2, "unit": "Hz", "quantity_kind": "frequency"}, "scope": {"split": "holdout"}}, {"split": "holdout"}
            script = ('(out / "mean.json").write_bytes(target.read_bytes())\n'
                      '(out / "next.json").write_bytes(target.read_bytes())\n')
        (package / "measure.py").write_text(header + script)
        specpath.write_text(json.dumps(spec))
        self.enterContext(patch.object(series, "METHOD", method))
        self.enterContext(patch.object(series, "FIXTURE", package))
        (work / "release").mkdir()
        (work / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts", target_is_directory=True)
        rulepath = work / "rule.json"
        rulepath.write_text(json.dumps(rule))
        self.run, source = series.start_series_goal(self, conn, work, readings=target,
                                                    extra_files=[{"role": roles[1], "path": str(rulepath)}])
        files = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])["files"]
        node = dict(op="add_node", node="local:measure", branch="local:b", capability=method, inputs=[source, files[1]["artifact_ref"]],
                    parameters={}, depends_on=[], question="Evaluate the admitted object.")
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=draft(
            {**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))
        nid = adopted["aliases"]["local:measure"]
        # Legacy Jobs predate this settlement field. Keep the actual admission, execution,
        # publications and digests, suppressing only the new prospective evaluator.
        writer = patch("gx_core.p0.v62_outputs.assess_required_claims", return_value=[], create=True) if legacy else nullcontext()
        with writer:
            state = named_ports.NamedOutputs.settle(self, [nid], conn)[nid]
        self.assertEqual(state["status"], "SUCCEEDED", dict(state))
        proof = manifest.read_manifest(conn, state["job_id"])
        self.assertEqual(proof["admission"]["science_contract"]["required_claims"], claims)
        _attach_run_flags(conn, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        self.assertIsNotNone(v6_goal.ensure_task(conn, self.run))
        brief = json.loads(conn.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? ORDER BY event_cursor DESC LIMIT 1", (self.run,)).fetchone()[0])
        close = v6_native._close_decision({"conclusion": "Recorded the evaluation.", "evidence_refs": [source],
                                          "stop_reason": "SCIENTIFIC_COMPLETION"})
        v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=close)
        v6_jobs.advance(conn, self.run)
        files = research_report.export(conn, self.run, work, {})
        result = Path(files["result"])
        return json.loads(result.read_bytes()), result.with_name("REPORT.md").read_text(), brief

    def geometry(self, bond, unit, threshold, status, verdict, *, pose="MET"):
        clause = {"metric_id": "frozen_closure_bond_angstrom", "operator": "in", "threshold": threshold,
                  "quantity_kind": "length", **({"unit": unit} if unit else {})}
        result, md, brief = self.dispatch({"frozen_closure_geometry": clause}, bond=bond, pose=pose)
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry"]
        adjudication = result["molecule_adjudications"][0]["molecule_verdict"]
        print(f"{self.id()}: {bond} Å vs {threshold} {unit}: {row['status']} / {adjudication}", flush=True)
        self.assertEqual((row["status"], adjudication), (status, verdict))
        self.assertEqual((row["value"], row["unit"], row["threshold"], row.get("threshold_unit")), (bond, "angstrom", threshold, unit))
        self.assertEqual(brief["closure_assessments"][0]["status"], status)
        self.assertIn(row["metric_id"], md)
        self.assertIn(verdict, md)

    def test_angstrom(self):
        self.geometry(1.33, "angstrom", [1.28, 1.38], "MET", "PROMOTABLE")

    def test_nanometer(self):
        self.geometry(1.33, "nm", [0.128, 0.138], "MET", "PROMOTABLE")

    def test_lower_endpoint(self):
        self.geometry(1.28, "nm", [0.128, 0.138], "MET", "PROMOTABLE")

    def test_upper_endpoint(self):
        self.geometry(1.38, "nm", [0.128, 0.138], "MET", "PROMOTABLE")

    def test_outside(self):
        self.geometry(1.381, "nm", [0.128, 0.138], "UNMET", "UNMET")

    def test_unknown_unit(self):
        self.geometry(1.33, None, [1.28, 1.38], "UNASSESSED", "UNASSESSED")

    def test_incompatible_unit(self):
        self.geometry(1.33, "second", [1.28, 1.38], "UNASSESSED", "UNASSESSED")

    def test_other_required_measurement(self):
        self.geometry(1.33, "nm", [0.128, 0.138], "MET", "UNMET", pose="UNMET")

    def test_candidate_bound_generic_clause_participates_in_promotion(self):
        digest = hashlib.sha256(TWO_CHAINS.replace("1.346 3 1", "1.33 3 1").encode()).hexdigest()
        claims = {"frozen_closure_geometry": {"metric_id": "frozen_closure_bond_angstrom", "threshold": [0.128, 0.138],
                                               "operator": "in", "unit": "nm"},
                  "reader_check": {"metric_id": "accepted", "output_name": "qc.json", "expected": True,
                                   "scope": {"candidate": "AG", "conformer_structure_sha256": digest}}}
        result, md, brief = self.dispatch(claims, bond=1.33)
        rows = {r["dimension"]: r for r in result["evidence_table"]["rows"]}
        self.assertEqual(rows["frozen_closure_geometry"]["status"], "MET")
        self.assertEqual(rows["reader_check"]["status"], "UNMET")
        self.assertTrue(rows["reader_check"]["affects_promotion"])
        self.assertEqual(result["molecule_adjudications"][0]["molecule_verdict"], "UNMET")
        self.assertFalse(result["promotable_candidates"])
        self.assertTrue(any("reader_check" in line and "UNMET" in line for line in md.splitlines()))

    def test_multiply_bound_evaluation_is_unassessed(self):
        claims = {"reader_check": {"metric_id": "accepted", "output_name": "qc.json",
                                   "scope": {"candidate": "AG"}, "expected": False}}
        result, md, brief = self.dispatch(claims, bond=1.33, multiple=True)
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "reader_check"]
        self.assertEqual((row["measured_state"], row["status"]), ("MET", "UNASSESSED"))
        self.assertIn("candidate_scope_unresolved", row["missing_reasons"])
        self.assertFalse(result["promotable_candidates"])

    def test_old_settlement_replays_admitted_claim_and_original(self):
        rule = {"metric_id": "leakage_detected", "output_name": "mean.json", "expected": False}
        result, md, brief = self.dispatch({"absence_of_leakage": rule}, legacy=True)
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "absence_of_leakage"]
        self.assertEqual((row["value"], row["status"]), (False, "MET"))
        self.assertTrue(row["source_artifact_ref"])
        self.assertTrue(any("absence_of_leakage" in line and "MET" in line for line in md.splitlines()))

    def test_declared_output_polarity_scope_and_missing(self):
        def clause(metric, expected, *, output="mean.json", split="holdout"):
            return {"metric_id": metric, "expected": expected, "pointer": "/" + metric, "scope": {"split": split},
                    **({"output_name": output} if output else {})}

        claims = {"split_identity": clause("split_identity", True),
                  "absence_of_leakage": clause("leakage_detected", False),
                  "missing": clause("subject_verified", True),
                  "wrong_scope": clause("leakage_detected", False, split="training"),
                  "ambiguous": clause("split_identity", True, output=None),
                  "bare_length": {**clause("scalar", None), "operator": "<=", "unit": "angstrom", "threshold": 2},
                  "wrong_polarity_type": clause("split_identity", 0),
                  "wrong_kind": {"metric_id": "typed", "output_name": "mean.json", "operator": ">=",
                                 "threshold": 1, "unit": "1/s", "quantity_kind": "activity"}}
        del claims["bare_length"]["expected"]
        result, md, brief = self.dispatch(claims)
        rows = {r["dimension"]: r for r in result["evidence_table"]["rows"] if r["dimension"] in claims}
        states = {k: r["status"] for k, r in rows.items()}
        print(f"{self.id()}: {states}", flush=True)
        self.assertEqual(states, {"split_identity": "UNMET", "absence_of_leakage": "MET", "missing": "UNASSESSED",
                                  "wrong_scope": "UNASSESSED", "ambiguous": "UNASSESSED", "bare_length": "UNASSESSED",
                                  "wrong_polarity_type": "UNASSESSED", "wrong_kind": "UNASSESSED"})
        self.assertEqual(rows["absence_of_leakage"]["value"], False)
        self.assertEqual(rows["absence_of_leakage"]["source_pointer"], "/leakage_detected")
        self.assertTrue(rows["absence_of_leakage"]["source_artifact_ref"])
        self.assertEqual({r["dimension"]: r["status"] for r in brief["scientific_settlements"][0]["required_claim_assessments"]}, states)
        for key, status in states.items():
            self.assertTrue(any(key in line and status in line for line in md.splitlines()), key)


if __name__ == "__main__":
    unittest.main()
