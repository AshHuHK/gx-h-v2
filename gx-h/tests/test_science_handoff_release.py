"""Release tests for sealed scientific I/O and run-bound method registration."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.capabilities import registry
from gx_core.p0 import handoff_adapters, sci_verification, v6_goal, v6_jobs, version_routing
from gx_core.persistence import store

FIXTURE = Path(__file__).parent / "fixtures/phase1_portable/6eqe"
FREEZE = "eval-macrocycle-profile-freeze"


class ScienceHandoffRelease(unittest.TestCase):
    def test_current_rosetta_keeps_native_no_score_denominators(self):
        capability = "rosetta-interface-filter@4"
        document = {
            "schema": "gx.candidate_cohort/4", "cohort_id": "no-coordinate-pairs", "target_id": "fixture",
            "produced_by": {"capability": capability, "env_id": "gx-rosetta-mcp"},
            "candidates": [], "denominators": {"evaluated": 0, "filters_applied": 0, "filters_passed": 0},
        }
        view, adapter = handoff_adapters.adapt_output_document_for_validation(capability, "candidate-cohort.json", document)
        self.assertIsNone(adapter)
        self.assertIs(view, document)
        self.assertTrue(sci_verification.validate_science_io_document(view)["valid"])

    def test_real_member_extension_survives_archiving_and_receives_a_precise_diagnostic(self):
        cohort = json.loads((FIXTURE / "rfd4/candidate-cohort.json").read_bytes())
        original = deepcopy(cohort)
        raw = sci_verification.validate_science_io_document(cohort)
        self.assertEqual(raw["validator"], "jsonschema.Draft202012Validator")
        self.assertFalse(raw["valid"])
        for index, candidate in enumerate(cohort["candidates"]):
            for member_index, member in enumerate(candidate["conformer_members"]):
                path = (f"/candidates/{index}/conformer_members/{member_index}/topology_evidence"
                        "/coordinate_measured_closure/oxt_absent_at_c_terminus")
                value = member["topology_evidence"]["coordinate_measured_closure"]["oxt_absent_at_c_terminus"]
                self.assertIn(f"{path}: expected no additional property; actual {value}", raw["errors"])

        capability = "rfd4-macrocycle-design@1"
        view, receipt = handoff_adapters.adapt_output_document_for_validation(capability, "candidate-cohort", cohort)
        self.assertEqual(cohort, original)
        self.assertEqual(view["produced_by"], original["produced_by"])
        self.assertEqual(receipt["adapter_id"], "rfd4_macrocycle_handoff_view/2")
        self.assertEqual(view["candidates"][0]["topology_evidence"], cohort["candidates"][0]["topology_evidence"])
        self.assertTrue(sci_verification.validate_science_io_document(view)["valid"])
        # A different extra property and a malformed value of the known field remain visible.
        member = cohort["candidates"][0]["conformer_members"][0]
        closure = member["topology_evidence"]["coordinate_measured_closure"]
        closure.update(oxt_absent_at_c_terminus="unknown", extra_observation=17)
        modified, _ = handoff_adapters.adapt_output_document_for_validation(capability, "candidate-cohort", cohort)
        errors = sci_verification.validate_science_io_document(modified)["errors"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("extra_observation: expected no additional property; actual 17" in e for e in errors))
        self.assertTrue(any("oxt_absent_at_c_terminus: expected no additional property; actual 'unknown'" in e for e in errors))

    def test_verified_default_attaches_and_binds_an_archived_target_spec(self):
        scope = {"enabled": {FREEZE + "@1", FREEZE + "@2"}, "selectable": set(),
                 "disabled": set(), "is_banned": lambda _: False}
        capability = version_routing.resolve_with_receipt(FREEZE, scope)[0]
        self.assertEqual(capability, FREEZE + "@2")
        self.assertEqual(version_routing.resolve_with_receipt(FREEZE + "@1", scope)[0], FREEZE + "@1")
        src = FIXTURE / "target-spec.json"
        with tempfile.TemporaryDirectory() as directory, closing(store.open_store(Path(directory) / "gx.db")) as conn:
            spec = {"project": "handoff", "mode": "goal", "objective": "Check the profile against the archived material.",
                    "plugins": ["org.gx.eval-cards.macrocycle@1.4.0"], "capabilities": [capability],
                    "input_files": [{"role": "target_spec", "path": str(src.resolve())}]}
            run = v6_goal.start(conn, spec, run_key="profile-attachment", current=None)["run_id"]
            data = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
            attached, = data["inputs"]["capability_catalog"]
            self.assertEqual(attached["capability_version"], capability)
            self.assertEqual(attached["required_governed_roles"], ["target_spec"])
            method = registry.candidate(conn, capability)
            self.assertEqual(method["manifest"]["weights"], [])
            self.assertEqual(method["manifest"]["required_data"], [])
            ref = data["files"][0]["artifact_ref"]
            inputs, params = v6_jobs.bind_inputs(conn, run, capability, method, [ref], {}, writable=False)
            self.assertEqual(inputs, {"target_spec": ref})
            self.assertEqual(ArtifactService(conn).read_json(inputs["target_spec"]), json.loads(src.read_bytes()))
            self.assertEqual(params, method["manifest"]["parameter_defaults"])

    def test_holo_installed_manifest_attaches_with_registered_scalar_readers(self):
        capability = "eval-enzyme-holo@3"
        with tempfile.TemporaryDirectory() as directory, closing(store.open_store(Path(directory) / "gx.db")) as conn:
            spec = {"project": "handoff", "mode": "goal", "objective": "Check the declared report measures.",
                    "plugins": ["org.gx.eval-enzyme-holo@1.1.0"], "capabilities": [capability]}
            v6_goal.start(conn, spec, run_key="holo-attachment", current=None)
            report, = registry.candidate(conn, capability)["manifest"]["outputs"]
            measures = report["metric_specs"]
            self.assertEqual({name: record["op"] for name, record in measures.items()}, {
                "mean_plddt": "decimal/1", "motif_heavy_atom_rmsd_angstrom": "decimal/1"})
            for record in measures.values():
                self.assertEqual(record["scope"], {"structure": "/structure_sha256", "motif": "/motif_id"})
