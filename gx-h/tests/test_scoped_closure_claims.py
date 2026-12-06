"""Exercise the same admitted coordinate rules through settlement, close and both report outputs."""
import json
from pathlib import Path

from gx_core.p0 import research_report, upgrade_flags
from . import test_frozen_closure_assessment as fixtures
from .test_publication_custody import ProductionStudy
from .test_wave3_integrated_upgrade import _attach_run_flags


class ScopedClosureTests(ProductionStudy):
    pin = fixtures.FrozenClosureTests.pin
    conditions = fixtures.FrozenClosureTests.conditions
    settle = fixtures.FrozenClosureTests.settle

    def inputs(self, tag, families):
        target, criteria = self.conditions(tag)
        rule = self.assets.read_json(criteria["artifact_ref"])
        rule["dimensions"]["inter_model_consensus"]["min_independent_families"] = families
        rule["divergence_adjudication_policy"] = "conformer_scoped_unanimous"
        return target, self.pin("evaluation_criteria", rule, "frozen-" + tag)

    def report(self):
        _attach_run_flags(self.conn, self.rid, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        self.close()
        path = Path(research_report.export(self.conn, self.rid, self.directory, {})["result"])
        return json.loads(path.read_bytes()), (path.parent / "REPORT.md").read_text()

    def pair(self, sequences, lengths, with_files=True):
        pins = self.inputs("same", 2)
        for i, (method, name, value) in enumerate(zip(("af2-macrocycle-cofold-eval", "macrocycle-boltz2-cofold-eval"),
                                                        sequences, lengths, strict=True)):
            self.settle(pins, method, value, tag=str(i), sequence=name, publish_coordinates=with_files)
        result, markdown = self.report()
        table = result["evidence_table"]
        molecule, = table["molecule_adjudications"]
        rows = [r for r in table["rows"] if r["dimension"] == "frozen_closure_geometry"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["affects_promotion"] for r in rows))
        self.assertIn(molecule["molecule_verdict"], markdown)
        return result, rows, molecule

    def failed_pair(self, seqs):
        result, rows, molecule = self.pair(seqs, (1.50, 1.33))
        self.assertEqual(result["promotable_candidates"], [])
        self.assertEqual(molecule["molecule_verdict"], "UNMET")
        self.assertEqual({(r["value"], r["status"]) for r in rows}, {(1.50, "UNMET"), (1.33, "MET")})
        self.assertEqual({r["candidate"] for r in rows}, {"AG"})
        self.assertTrue(all(r["endpoints"]["endpoint_a"]["atom"] == "C" for r in rows))

    def test_original_spelling(self):
        self.failed_pair(("AG", "AG"))

    def test_rotated_spelling(self):
        self.failed_pair(("GA", "GA"))

    def test_mixed_spelling(self):
        self.failed_pair(("AG", "GA"))

    def test_all_passing(self):
        result, _, molecule = self.pair(("GA", "AG"), (1.33, 1.33))
        self.assertEqual(molecule["molecule_verdict"], "PROMOTABLE")
        self.assertEqual(result["promotable_candidates"], [molecule["candidate"]])

    def test_missing_original(self):
        result, rows, molecule = self.pair(("GA", "AG"), (1.50, 1.33), with_files=False)
        self.assertEqual(molecule["molecule_verdict"], "UNASSESSED")
        self.assertEqual(result["promotable_candidates"], [])
        self.assertTrue(all(r["value"] is None and r["threshold"] == [1.28, 1.38]
                            and "closure_coordinate_missing" in r["missing_reasons"] for r in rows))

    def test_two_targets_in_final_exports(self):
        left, right = self.inputs("left", 1), self.inputs("right", 1)
        self.settle(left, "af2-macrocycle-cofold-eval", 1.50, tag="af2")
        self.settle(right, "macrocycle-boltz2-cofold-eval", 1.33, tag="boltz")
        result, markdown = self.report()
        self.assertTrue(result["promotable_candidates_scope_required"])
        self.assertEqual(result["promotable_candidates"], [])
        self.assertEqual({(r["target_spec_sha256"], r["molecule_verdict"]) for r in result["molecule_adjudications"]},
                         {(left[0]["sha256"], "UNMET"), (right[0]["sha256"], "PROMOTABLE")})
        self.assertIn(right[0]["sha256"], markdown)

    def test_bound_inputs_freeze_requirements_before_candidates_exist(self):
        from gx_core.p0.v6_jobs import bind_inputs
        target, rule = self.inputs("not-evaluated", 2)
        method = {"manifest": {"entry": {"argv_template": ["reader", "{in.target_spec}", "{in.evaluation_criteria}"]},
                               "method_card": {}}}
        frozen = {}
        bound, _ = bind_inputs(self.conn, self.rid, "af2-macrocycle-cofold-eval@1", method,
                               [target["artifact_ref"], rule["artifact_ref"]], {}, writable=True, science_contract=frozen)
        self.assertEqual(bound, {"target_spec": target["artifact_ref"], "evaluation_criteria": rule["artifact_ref"]})
        self.assertEqual((frozen["target_spec_sha256"], frozen["criteria_sha256"]), (target["sha256"], rule["sha256"]))
        self.assertEqual(frozen["required_claims"]["frozen_closure_geometry"]["threshold"], [1.28, 1.38])
        self.assertEqual(frozen["required_claims"]["inter_model_consensus"]["threshold"], 2)

    def test_periodic_rotation_does_not_map_distinct_coordinate_positions(self):
        from adapters.scientific.method_contracts import coordinate_binding
        observed = {"candidate": "GAGA", "chain": "P", "simple_ring_endpoints": True}
        self.assertIsNone(coordinate_binding({"sequence": "AGAG"}, observed))
        self.assertIsNone(coordinate_binding({"sequence": "GAGA", "chain_mapping": {"binder_chain": "Z"}}, observed))

    def test_typed_monomer_stereo_remains_part_of_coordinate_identity(self):
        from adapters.scientific.method_contracts import coordinate_binding, simple_monomers
        observed = {"candidate": "AG", "chain": "P", "simple_ring_endpoints": True}
        member = {"monomers": simple_monomers("GA"), "closure": {"kind": "head_tail", "bond_class": "amide"}}
        candidate = {"sequence": "GA", "member": member}
        self.assertEqual(coordinate_binding(candidate, observed), 1)
        member["monomers"][1]["stereochemistry"] = "D"
        self.assertIsNone(coordinate_binding(candidate, observed))

    def test_legacy_missing_target_keeps_reading_but_requires_scope(self):
        from .test_hotfix_1c1 import _settle_raw_job
        from .test_track25_consensus_families import cohort, criteria
        # Historical import with a real criterion artifact and no recoverable target binding.
        legacy = criteria(1, True, direct=False)
        del legacy["target_spec_sha256"]
        rule = self.pin("evaluation_criteria", legacy, "legacy")
        doc = cohort("historical", 1, rule["sha256"], "MET")
        path = self.directory / "legacy-cohort.json"
        path.write_text(json.dumps(doc))
        _settle_raw_job(self.conn, self.assets, run_id=self.rid, tag="legacy",
                        capability_id="af2-macrocycle-cofold-eval", capability_version="1", input_pins=[rule],
                        outputs_files={"candidate-cohort.json": (path, "gx_candidate_cohort", "application/json")})
        result, markdown = self.report()
        row, = result["molecule_adjudications"]
        self.assertEqual((row["candidate"], row["target_spec_sha256"], row["molecule_verdict"]), ("historical", None, "PROMOTABLE"))
        self.assertIn("historical", markdown)
        self.assertEqual(result["promotable_candidates"], [])
        self.assertTrue(result["promotable_candidates_scope_required"])
