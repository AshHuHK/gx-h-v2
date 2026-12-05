"""CPU release tests through package registration, real target preparation, publication and settlement."""
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import manifest as capability_manifest
from gx_core.p0 import consumption_gate, manifest, sci_verification, v6_decisions, v6_goal, v62_outputs
from gx_core.persistence import store
from gx_core.plugins import cli as plugin_cli
from gx_core.plugins.catalog import package_digest
from tests.test_scoped_structure_handoff import FIXTURES
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports, test_v62_outputs as series


CAPABILITY = "macrocycle-target-prep@5"
PACKAGE = "org.gx.macrocycle-target-prep"
VERSION = "1.2.2"
ROOT = config.HARNESS_ROOT


def two_chain_target():
    """Two linear copies of the observed 1QYS target, separated by 90 Å."""
    lines = (FIXTURES / "1qys/1qys.cif").read_text().splitlines()
    columns = [line.strip() for line in lines if line.startswith("_atom_site.")]
    atoms = [line.split() for line in lines if line.startswith("ATOM ")]
    rows = []
    for chain, shift in [("A", 0), ("B", 90)]:
        for atom in atoms:
            row = atom.copy()
            for col, value in [("label_asym_id", chain), ("auth_asym_id", chain), ("id", str(len(rows) + 1))]:
                row[columns.index("_atom_site." + col)] = value
            x = columns.index("_atom_site.Cartn_x")
            row[x] = str(float(row[x]) + shift)
            rows.append(" ".join(row))
    return "\n".join(["data_targets", "loop_", *columns, *rows, "#", ""])


class DeclaredTargetSettlement(unittest.TestCase):
    def run_job(self, work, spec_name):
        # Install the actual signed release or a rename-only test package into a fresh site.
        source = work / "package"
        shutil.copytree(ROOT / "plugins/installed" / PACKAGE / VERSION, source)
        if spec_name != "target-spec.json":
            method = source / "methods/macrocycle-target-prep.json"
            doc = json.loads(method.read_bytes())
            output = next(out for out in doc["manifest"]["outputs"] if out["kind"] == "file:gx_target_spec")
            output["name"] = spec_name
            method.write_text(json.dumps(doc))
            script = source / "job-scripts/target_prep.py"
            script.write_text(script.read_text().replace('out / "target-spec.json"', f'out / "{spec_name}"'))
        deployment = work / "release"
        shutil.copytree(ROOT / "config", deployment / "config")
        for name in ("contracts", "gx_core", "adapters"):
            (deployment / name).symlink_to(ROOT / name, target_is_directory=True)
        catalog = deployment / "config/workflow_packages.json"
        catalog.write_text('{"plugins":[]}')
        plugin_cli._install(source, package_digest(source), deployment / "plugins/installed", catalog)
        source_file = work / "input.cif"
        source_file.write_text(two_chain_target())
        with ExitStack() as stack:
            db = stack.enter_context(closing(store.open_store(work / "gx.db")))
            stack.enter_context(patch.object(config, "HARNESS_ROOT", deployment))
            stack.enter_context(patch.object(config, "CONFIG_DIR", deployment / "config"))
            stack.enter_context(patch.object(capability_manifest, "HARNESS_ROOT", deployment))
            spec = {"mode": "goal", "project": "target-roles", "research_effort": "quick",
                    "objective": "Prepare the supplied target chains", "plugins": [f"{PACKAGE}@{VERSION}"],
                    "capabilities": [CAPABILITY], "input_files": [{"role": "structure", "path": str(source_file)}]}
            self.run = v6_goal.start(db, spec, run_key="prepare", current=None)["run_id"]
            inputs = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0]
            ref = json.loads(inputs)["files"][0]["artifact_ref"]
            node = dict(op="add_node", branch="local:sample", node="local:prepare", capability=CAPABILITY,
                        inputs=[ref], parameters={"target_chains": "A,B"}, depends_on=[],
                        question="Which target chains are present?")
            scoped = {**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 120}}
            adopted = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, work), decision=draft(scoped, node))
            node_id = adopted["aliases"]["local:prepare"]
            row = named_ports.NamedOutputs.settle(self, [node_id], db)[node_id]
            self.assertEqual(row["status"], "SUCCEEDED", row["job_id"])
            completion = manifest.read_manifest(db, row["job_id"])["completion"]
            output = next(o for o in completion["outputs"] if o["kind"] == "gx_target_spec")
            self.assertEqual(output["declaration_name"], spec_name)
            receipt = completion["sci_verification_receipt"]
            raw = ArtifactService(db).read_bytes(receipt["artifact_ref"], expected_sha256=receipt["sha256"])
            doc = json.loads(raw)
            self.assertTrue(doc["schema_validation"]["valid"], doc["schema_validation"])
            structure, = doc["layer3_coordinate_recomputation"]["structures"]
            self.assertEqual(structure["evaluated_role"], "target")
            self.assertEqual(set(structure["evaluated_target_chains"]), {"A", "B"})
            self.assertIsNone(structure["ligand_chain"])
            self.assertFalse(structure["cyclic_required"])
            self.assertEqual(structure["published_target_spec_sha256s"], [output["sha256"]])
            self.assertEqual({r["eligibility_status"] for r in doc["consumption_eligibility"]}, {"ELIGIBLE"})
            return structure

    def test_published_two_chain_target_invariant_to_spec_filename(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            original = self.run_job(Path(a), "target-spec.json")
            renamed = self.run_job(Path(b), "receptor-spec.json")
            self.assertEqual(original, renamed)

    def competing_specs(self, alternate_kind):
        src = FIXTURES / "6ben/6BEN.cif"
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        files = {"ring.cif": (src, digest)}
        bindings = {"ring.cif": {"output_name": "ring.cif", "kind": "mmcif_structure"}}
        docs = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name, role, kind in [("receptor-spec.json", "target", "gx_target_spec"),
                                     ("target-spec.json", "binder", alternate_kind)]:
                spec = {"schema": "gx.target_spec/1", "target_id": "ring", "entities": [{"chain": "A", "role": role}],
                        "structure": {"format": "mmcif", "artifact_ref": "ring.cif", "sha256": digest}}
                path = Path(tmp) / name
                path.write_text(json.dumps(spec))
                files[name] = path, hashlib.sha256(path.read_bytes()).hexdigest()
                bindings[name] = {"output_name": name, "kind": kind}
                docs[name] = spec
            admission = {"inputs": [], "output_declarations": [
                {"name": name, "kind": "file:" + row["kind"]} for name, row in bindings.items()]}
            v62_outputs.bind_published(admission, list(bindings.values()))
            result = sci_verification.verify_staged_job_outputs(
                conn=None, run_id="r", job_id="j", admission=admission, capability=CAPABILITY,
                staged_files=files, staged_docs=docs, bound_outputs=bindings)
        struct, = result["layer3_coordinate_recomputation"]["structures"]
        return result, struct, {name: files[name][1] for name in docs}

    def test_conflicting_declarations_keep_attribution_unassessed(self):
        result, struct, digests = self.competing_specs("gx_target_spec")
        self.assertIsNone(struct["evaluated_role"])
        self.assertCountEqual(struct["published_target_spec_sha256s"], digests.values())
        self.assertEqual({(r["reason"], r["eligibility_status"]) for r in result["consumption_eligibility"]},
                         {("ambiguous_target_spec", "INELIGIBLE_UNASSESSED")})

    def test_ordinary_attachment_cannot_override_bound_cyclic_target(self):
        result, struct, digests = self.competing_specs("attachment")
        self.assertTrue(result["schema_validation"]["valid"])
        self.assertEqual(struct["published_target_spec_sha256s"], [digests["receptor-spec.json"]])
        self.assertEqual(struct["evaluated_role"], "target")
        self.assertTrue(struct["cyclic_required"])
        self.assertGreater(struct["closure"]["matching_original_struct_conn_count"], 0)

    def test_declared_port_use_controls_settlement_applicability(self):
        manifest_doc = {"applicable_domain": {"gx.science_handoff/1": {
            "port_purposes": {"specimen": "backbone_downstream"}}}}
        admission = {"inputs": [{"role": "specimen"}]}
        for output, expected in [({"name": "analysis.json", "kind": "result_table"}, True),
                                 ({"name": "attachment.cif", "kind": "attachment"}, False)]:
            with self.subTest(output=output):
                self.assertEqual(sci_verification.should_run_scientific_verification(
                    "test-method@4", admission, [output], {}, manifest_doc=manifest_doc), expected)

    def test_renamed_cohort_install_publishes_the_ledger_reference_readable_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            work = Path(tmp)
            source = work / "plugin"
            shutil.copytree(series.FIXTURE, source)
            method_file = source / "series.json"
            method = json.loads(method_file.read_bytes())
            actual, decoy = "observations.json", "candidate-cohort.json"
            method["manifest"]["outputs"] = [
                {"name": actual, "kind": "file:gx_candidate_cohort", "required": True},
                {"name": decoy, "kind": "file:attachment", "required": True},
            ]
            method_file.write_text(json.dumps(method))
            (source / "measure.py").write_text(
                'from pathlib import Path\nimport json,sys\n'
                'out = Path(sys.argv[2])\n'
                f'(out / "{actual}").write_text(json.dumps({{"schema":"gx.candidate_cohort/1",'
                '"target_id":"T","cohort_id":"C","candidates":[{"candidate_id":"sample","chemistry":"linear",'
                '"sequence":"G"}]}))\n'
                f'(out / "{decoy}").write_text(json.dumps({{"schema":"gx.candidate_cohort/1","note":"archived excerpt"}}))\n')
            stack.enter_context(patch.object(series, "FIXTURE", source))
            db_path = work / "gx.db"
            with closing(store.open_store(db_path)) as db:
                self.run, ref = series.start_series_goal(self, db, work)
                (work / "release/contracts").symlink_to(ROOT / "contracts", target_is_directory=True)
                node = dict(op="add_node", branch="local:sample", node="local:cohort", capability=series.METHOD,
                            inputs=[ref], parameters={}, depends_on=[], question="Which samples were observed?")
                scoped = {**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}}
                adopted = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, work), decision=draft(scoped, node))
                node_id = adopted["aliases"]["local:cohort"]
                row = named_ports.NamedOutputs.settle(self, [node_id], db)[node_id]
                self.assertEqual(row["status"], "SUCCEEDED")
                job = row["job_id"]
            with closing(store.open_store(db_path)) as db:
                completion = manifest.read_manifest(db, job)["completion"]
                output = next(o for o in completion["outputs"] if o["output_name"] == actual)
                receipt = completion["sci_verification_receipt"]
                doc = json.loads(ArtifactService(db).read_bytes(receipt["artifact_ref"], expected_sha256=receipt["sha256"]))
                self.assertEqual(doc["layer1_frozen_intent"]["cohort_output_name"], actual)
                self.assertTrue(doc["schema_validation"]["valid"])
                self.assertEqual({r["output_name"] for r in doc["consumption_eligibility"]}, {actual})
                records = db.execute("""SELECT downstream_purpose, artifact_ref, cohort_artifact_ref, output_name
                    FROM p0_consumption_eligibility_log WHERE job_id=?""", (job,)).fetchall()
                self.assertCountEqual([r["downstream_purpose"] for r in records],
                                      ["general_downstream", "backbone_downstream"])
                self.assertEqual({(r["artifact_ref"], r["cohort_artifact_ref"], r["output_name"]) for r in records},
                                 {(output["artifact_ref"], output["artifact_ref"], actual)})
                consumed = consumption_gate.check_artifact_consumable(
                    db, self.run, output["artifact_ref"], consumer_capability="test-consumer@1",
                    consumption_path="named_port", output_name="parent_cohort")
                self.assertTrue(consumed["eligible"])
                self.assertEqual(consumed["eligible_members"], ["sample"])
