"""A real isolated module callback must only offer already-granted, byte-identical material."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import shipped
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, v6_jobs, v6_native, version_routing
from test_enzyme_pipeline_v3 import _admit_study


METHODS = ("enzyme-thermompnn", "enzyme-sa-mpnn")


class LocalStudy(ResearchStudy):
    def _start_goal(self):
        _admit_study(
            self.directory, run_key="coordinate-fixtures", goal="Check instrument material identity.",
            input_files=self.spec_updates["input_files"], extra_spec=self.spec_updates)


class AuthorizedStructureIdentity(unittest.TestCase):
    def test_blind_module_receipt_and_unique_input_on_normal_decision(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = b"coordinate datum original"
        backbone = b"coordinate datum normalized"
        panel = {"structure_sha256": hashlib.sha256(original).hexdigest(),
                 "normalized_backbone_sha256": hashlib.sha256(backbone).hexdigest()}
        records = {"panel": json.dumps(panel).encode(), "original": original,
                   "backbone": backbone, "holo": b"different original capture"}
        files = []
        for role, value in records.items():
            path = work / (role + (".json" if role == "panel" else ".pdb"))
            path.write_bytes(value)
            files.append({"path": str(path), "role": role})

        families = version_routing.routing_config()["families"]
        versions = [families.get(m, {}).get("verified_default_version", m + "@1") for m in METHODS]
        original_bundle = shipped._package_bundle

        def fixture_bundle(package, reference):
            bundle = original_bundle(package, reference)
            manifest = bundle["manifest"]
            if manifest["capability_id"] in METHODS:
                manifest.update(env_id="control-plane-python", weights=[], required_data=[])
                manifest["entry"]["argv_template"] = [
                    "{env.python}", "-I", "-B", "{entry_script}", "{in.panel}", "{in.structure}", "{out.dir}"]
                manifest.setdefault("applicable_domain", {})["gx.method_contract/1"] = {
                    "input_slots": {"structure": {"authorized_lookup": True}},
                }
            return bundle

        # Keep this fixture's manifest digests inside its own catalogue cache.
        private_catalog = lru_cache(maxsize=2)(catalog_index._installed.__wrapped__)
        self.enterContext(patch.object(catalog_index, "_installed", private_catalog))
        self.enterContext(patch.object(shipped, "_package_bundle", fixture_bundle))
        budget = {
            "job_submissions": 8, "cpu_seconds": 40000, "worker_tasks": 20, "gpu_jobs": 0,
            "gpu_minutes": 0, "api_calls": 20, "tokens": 400000,
        }
        study = self.enterContext(LocalStudy(work, spec_updates={
            "capabilities": versions, "capability_collections": ["enzyme_stability"], "input_files": files,
            "run_budget": budget, "workspace_budget": budget, "research_modules": None,
        }))
        registered = study.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (study.run_id,)).fetchone()
        refs = {f["role"]: f["artifact_ref"] for f in json.loads(registered[0])["files"]}
        granted = [refs[role] for role in ("panel", "backbone", "holo")]
        module = study.call(study.lead, "gx_open_module", {
            "question": "Independently check the original identity of the assigned files.",
            "expected_output": "An identity receipt.", "input_refs": granted, "capabilities": versions,
            "sub_budget": {"job_submissions": 3, "cpu_seconds": 20000, "worker_tasks": 4, "api_calls": 5},
            "communication": "isolated", "operation_key": "coordinate-audit",
        }, "open-audit")
        seat = study.bind(module["task_id"])

        def node(cap, inputs):
            return {"op": "add_node", "node": "local:" + cap.split("@")[0], "branch": module["branch_id"],
                    "capability": cap, "inputs": inputs, "parameters": {}, "question": "Read supplied file."}

        def decide(ops, call_id):
            request = {"threadId": seat.thread, "turnId": seat.turn, "namespace": "gx",
                       "tool": v6_native.DECIDE, "callId": call_id, "arguments": {
                           "decision": {"ops": ops, "rationale": "Check the assigned coordinates."}}}
            return study.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": request}))

        for cap in versions:
            wrong = decide([node(cap, [refs["panel"], refs["holo"]])], "wrong-" + cap)
            count = study.conn.execute("SELECT count(*) FROM v6_nodes WHERE run_id=?", (study.run_id,)).fetchone()[0]
            self.assertEqual(count, 0, "An explicitly wrong identity was adopted")
            self.assertFalse(wrong["success"])
            reason = json.loads(wrong["contentItems"][0]["text"])
            self.assertEqual(reason.get("options"), [refs["backbone"]], reason)
            self.assertNotIn(refs["original"], json.dumps(wrong))
        # A seat with no authorized match or with both recorded identities must choose explicitly.
        for cap in versions:
            for visible, expected in (([refs["panel"]], []), (list(refs.values()), [refs["original"], refs["backbone"]])):
                candidate = node(cap, [refs["panel"]])
                candidate["depends_on"] = []
                with self.assertRaises(SchemaInvalid) as error:
                    v6_jobs.validate_node(study.conn, study.run_id, candidate, visible_refs=set(visible))
                self.assertCountEqual(error.exception.details["options"], expected)
        adopted = study.call(seat, v6_native.DECIDE, {"decision": {
            "ops": [node(versions[0], {"panel": refs["panel"]}), node(versions[1], [refs["panel"]])],
            "rationale": "Use the authorized input with the registered digest."}}, "use-one-visible")
        for cap in versions:
            node_id = adopted["aliases"]["local:" + cap.split("@")[0]]
            record = study.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (node_id,)).fetchone()
            self.assertEqual(json.loads(record[0])["inputs"], [refs["panel"], refs["backbone"]])
        # An independent, blind decision can plan both methods before the named
        # upstream result exists. The formal binder receives its resolved panel.
        deferred = study.call(study.lead, "gx_open_module", {
            "question": "Check the panel supplied by a declared upstream instrument.",
            "expected_output": "Two original identity receipts.", "input_refs": granted, "capabilities": versions,
            "sub_budget": {"job_submissions": 3, "cpu_seconds": 20000, "worker_tasks": 4, "api_calls": 5},
            "communication": "isolated", "operation_key": "deferred-coordinate-audit",
        }, "open-deferred")
        second = study.bind(deferred["task_id"])
        producer = dict(node(versions[0], [refs["panel"], refs["backbone"]]), branch=deferred["branch_id"], node="local:producer")
        deferred_ops = [dict(node(cap, ["local:producer"]), branch=deferred["branch_id"], depends_on=["local:producer"])
                        for cap in versions]
        planned = study.call(second, v6_native.DECIDE, {"decision": {"ops": [producer, *deferred_ops],
                             "rationale": "Use the declared upstream instrument."}}, "plan-before-panel")
        for cap in versions:
            node_id = planned["aliases"]["local:" + cap.split("@")[0]]
            persisted = v6_jobs._node(study.conn, study.run_id, node_id)
            self.assertEqual(json.loads(persisted["spec_json"])["inputs"], [planned["aliases"]["local:producer"]])
            wrong_inputs = [refs["panel"], refs["holo"]]
            with self.assertRaises(SchemaInvalid) as error:
                v6_jobs._compile(study.conn, persisted, wrong_inputs)
            self.assertEqual(error.exception.details["options"], [refs["backbone"]])
            v6_jobs._compile(study.conn, persisted, [refs["panel"]])
            attempt = study.conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (node_id,)).fetchone()
            manifest = ArtifactService(study.conn).read_input_manifest(json.loads(attempt[0])["input_manifest_ref"])
            self.assertEqual({e["role"]: e["artifact_ref"] for e in manifest["entries"]},
                             {"panel": refs["panel"], "structure": refs["backbone"]})
