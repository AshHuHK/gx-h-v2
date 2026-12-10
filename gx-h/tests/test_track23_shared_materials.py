"""Run the normal decision, material binding, process and receipt path with fixed instrument output."""
from contextlib import closing
import json
from functools import lru_cache
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from gx_core.capabilities import shipped
from gx_core.errors import SchemaInvalid
from gx_core.jobs.service import JobService
from gx_core.p0 import catalog_index, v6_goal, v6_jobs, version_routing
from gx_core.persistence import store
from tests.frozen_method_fixture import frozen_options
from test_enzyme_pipeline_v3 import _admit_study, lead, native_state


METHODS = ("enzyme-dltkcat", "enzyme-catpred", "enzyme-catapro")


BRANCH = {
    "op": "open_branch", "branch": "local:control", "hypothesis": "Check material formats.",
    "alternative": "An incomplete input must be corrected.", "method_family": "fixture",
    "discriminating_observation": "Job receipt", "stop_condition": "All three fixtures are read.",
}


def node(method, panel, assay):
    return {
        "op": "add_node", "branch": "local:control", "node": "local:" + method,
        "capability": method + "@4", "inputs": [panel, assay], "parameters": {}, "depends_on": [],
        "question": "Read the two instrument fixtures.",
    }


class SharedMaterialPreflight(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        work = Path(tmp)
        fixtures = {
            "panel": {"variants": [{"id": "fixture", "mutations": [{"pos": "1"}]}]},
            "badpanel": {"variants": [{"id": "fixture", "mutations": [{"position": 1}]}]},
            "nullpanel": {"variants": [{"id": "fixture", "mutations": [{"pos": None}, {}]}]},
            "assay": {"duration_minutes": 60}, "badassay": {"duration_minutes": None},
        }
        files = []
        for role, payload in fixtures.items():
            path = work / (role + ".json")
            path.write_text(json.dumps(payload))
            files.append({"role": role, "path": str(path)})

        original_bundle = shipped._package_bundle

        def fixture_bundle(package, reference):
            bundle = original_bundle(package, reference)
            manifest = bundle["manifest"]
            if manifest["capability_id"] in METHODS and manifest["version"] in ("3", "4"):
                # The runner uses the test interpreter and has no model or data dependencies.
                manifest.update(env_id="control-plane-python", weights=[], required_data=[])
                manifest["entry"]["argv_template"] = [
                    "{env.python}", "-I", "-B", "{entry_script}", "{in.panel}", "{in.assay}", "{out.dir}"]
            return bundle

        # Keep this fixture's manifest digests inside its own catalogue cache.
        private_catalog = lru_cache(maxsize=2)(catalog_index._installed.__wrapped__)
        self.enterContext(patch.object(catalog_index, "_installed", private_catalog))
        self.enterContext(patch.object(shipped, "_package_bundle", fixture_bundle))
        self.state, self.rid = _admit_study(
            work, run_key="control", goal="Check instrument fixture admission.", input_files=files,
            extra_spec={
                "capability_collections": ["enzyme_activity"],
                "capability_options": frozen_options(*(f"{m}@{v}" for m in METHODS for v in (3, 4))),
                "run_budget": {"job_submissions": 10, "cpu_seconds": 20000, "worker_tasks": 20,
                               "gpu_jobs": 0, "gpu_minutes": 0, "api_calls": 20, "tokens": 400000},
            })
        self.enterContext(native_state(self.state))
        self.db = self.enterContext(closing(store.open_store(self.state / "gx.db")))
        inputs = self.db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.rid,)).fetchone()
        self.refs = {row["role"]: row["artifact_ref"] for row in json.loads(inputs[0])["files"]}

    def test_shared_fields_rejected_before_jobs_then_all_three_dispatch(self):
        v6_goal.ensure_task(self.db, self.rid)
        owner = lead(self.db, self.rid, self.state)
        for method in METHODS:
            invalid = node(method, self.refs["badpanel"], self.refs["badassay"])
            with self.assertRaises(SchemaInvalid) as error:
                owner("gx_decide_revision", {"decision": {"ops": [BRANCH, invalid], "rationale": "Check fixtures."}})
            self.assertIn("pos", str(error.exception))
            self.assertIn("duration_minutes", str(error.exception))
        n_jobs = self.db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (self.rid,)).fetchone()[0]
        self.assertEqual(n_jobs, 0)

        original_spec = JobService._spec

        def fixed_instrument(service, *args):
            spec = original_spec(service, *args)
            spec["argv"] = [
                sys.executable, "-I", "-B", "-c",
                """from functools import lru_cache
from pathlib import Path; Path("report.json").write_text('{"n_scored": 1}')""",
            ]
            return spec

        corrected = [node(method, self.refs["panel"], self.refs["assay"]) for method in METHODS]
        with patch.object(JobService, "_spec", fixed_instrument):
            owner("gx_decide_revision", {"decision": {"ops": [BRANCH, *corrected], "rationale": "Check fixtures."}})
            deadline = time.monotonic() + 40
            while True:
                v6_jobs.advance(self.db, self.rid)
                jobs = self.db.execute(
                    "SELECT capability_id, status, capability_version FROM jobs WHERE run_id=?", (self.rid,)
                ).fetchall()
                if len(jobs) == 3 and all(row[1] in {"SUCCEEDED", "FAILED", "CANCELLED"} for row in jobs):
                    break
                if time.monotonic() >= deadline:
                    self.fail(f"Timed out waiting for fixture receipts: {[tuple(row) for row in jobs]}")
                time.sleep(0.05)
        self.assertEqual({tuple(row) for row in jobs}, {(method, "SUCCEEDED", "4") for method in METHODS})

    def test_null_and_missing_positions_reported_with_assay_before_dispatch(self):
        v6_goal.ensure_task(self.db, self.rid)
        owner = lead(self.db, self.rid, self.state)
        for method in METHODS:
            invalid = node(method, self.refs["nullpanel"], self.refs["badassay"])
            with self.assertRaises(SchemaInvalid) as error:
                owner("gx_decide_revision", {"decision": {"ops": [BRANCH, invalid], "rationale": "Check fixtures."}})
            for field in ("variants[0].mutations[0].pos", "variants[0].mutations[1].pos", "duration_minutes"):
                self.assertIn(field, str(error.exception))
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (self.rid,)).fetchone()[0], 0)

    def test_old_explicit_and_historical_nodes_stay_at_version_three(self):
        v6_goal.ensure_task(self.db, self.rid)
        owner = lead(self.db, self.rid, self.state)
        old_nodes = [dict(node(method, self.refs["panel"], self.refs["assay"]), capability=method + "@3")
                     for method in METHODS]
        owner("gx_decide_revision", {"decision": {"ops": [BRANCH, *old_nodes], "rationale": "Review old bindings."}})
        self.db.execute("UPDATE runs SET inputs_json=json_set(inputs_json,'$.historical_replay',1) WHERE run_id=?",
                        (self.rid,))
        for method in METHODS:
            scope = {"enabled": {method + "@3", method + "@4"}, "selectable": set(),
                     "disabled": set(), "is_banned": lambda _: False}
            resolved, _, _, receipt = version_routing.resolve_with_receipt(method, scope, conn=self.db, run_id=self.rid)
            self.assertEqual((resolved, receipt["resolution_source"]), (method + "@3", "historical_replay_pin"))

    def test_unfinished_upstream_can_be_scheduled_before_bytes_exist(self):
        v6_goal.ensure_task(self.db, self.rid)
        owner = lead(self.db, self.rid, self.state)
        producer = node("enzyme-catapro", self.refs["panel"], self.refs["assay"])
        consumer = node("enzyme-catpred", self.refs["panel"], producer["node"])
        consumer["depends_on"] = [producer["node"]]
        result = owner("gx_decide_revision", {"decision": {
            "ops": [BRANCH, producer, consumer], "rationale": "Reserve a downstream read before its input is ready."}})
        self.assertTrue(result)
        count = self.db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (self.rid,)).fetchone()[0]
        self.assertEqual(count, 0)
