"""An explicit empty method contract must survive the numerical job's entire lifetime."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from adapters.scientific import enzyme_claims, method_contracts
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.native_release import native_state
from gx_core.p0 import (harness_policy, manifest, research_report, v6_goal, v6_jobs, v6_native,
                        v6_recipes, v62_outputs, v62_sources)
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins
from tests import test_v62_outputs as series, test_v6_named_ports as ports
from tests.test_phase17_observation_audit import ClosingLead
from tests.test_v6_decisions import branch, draft


class PluginContract(unittest.TestCase):
    def start(self, hook, *, criteria=False):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(self.tmp))
        self.db = self.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        package = shutil.copytree(series.FIXTURE, self.tmp / "plugin")
        self.enterContext(patch.object(series, "FIXTURE", package))
        if hook:
            file = package / "gx_plugin.json"
            pkg = json.loads(file.read_bytes())
            pkg["extensions"].append(dict(id="contract", contract="goal_method", version="1.0"))
            file.write_text(json.dumps(pkg))
            (package / "plugin.py").write_text(
                f"def contract(capability):\n    {hook}\n"
                'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                f'    ctx.goal_methods.register("{series.METHOD}", science_contract=contract)\n')
        file = package / "series.json"
        spec = json.loads(file.read_bytes())
        spec["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        spec["manifest"]["outputs"][0]["metric_specs"] = {
            "value": dict(reader="json/1", op="decimal/1", pointer="/value", places=0, unit="1")}
        files = []
        if criteria:
            spec["manifest"]["entry"]["argv_template"].insert(-1, "{in.evaluation_criteria}")
            script = package / "measure.py"
            script.write_text(script.read_text().replace("main(*sys.argv[1:])", "main(sys.argv[1], sys.argv[-1])"))
            path = self.tmp / "bounds.json"
            path.write_text('{"bounds":[1,10]}')
            files.append({"role": "evaluation_criteria", "path": str(path)})
        file.write_text(json.dumps(spec))
        (self.tmp / "release").mkdir()
        (self.tmp / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        self.run, self.raw = series.start_series_goal(self, self.db, self.tmp,
            extra_files=files, extra_spec={"harness_policy": harness_policy.VERSION})
        v6_goal.record_observation(self.db, self.run, self.raw, source="instrument", acquisition=series.acquired("sample"))
        inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        self.inputs = [dict(role=f["role"], ref=f["artifact_ref"]) for f in inputs["files"]]
        self.roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        self.world = ClosingLead(self)
        self.compat = self.enterContext(patch.object(method_contracts, "compatible_contract", return_value={}))
        self.bound = self.enterContext(patch.object(enzyme_claims, "bound_epistasis_contract", return_value={}))

    def lead(self):
        actor = self.world.next_actor("run")
        return lambda tool, **args: self.world.call(actor, tool, args, tool)

    def submit(self, name="sample"):
        node = dict(op="add_node", branch="local:" + name, node="local:mean", capability=series.METHOD,
                    inputs=self.inputs, parameters={}, question="What is the mean?")
        body = draft({**branch(name), "discriminating_observation": "mean of the recorded series",
                      "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}}, node)
        body["rationale"] = "Summarize the recorded values."
        result = self.lead()(v6_native.DECIDE, decision=body)
        nid = result["aliases"]["local:mean"]
        return ports.NamedOutputs.settle(self, [nid], self.db)[nid]

    def check_fallback(self, explicit):
        for fn in (self.compat, self.bound):
            if explicit:
                fn.assert_not_called()
            else:
                fn.assert_called()
            fn.reset_mock()

    def attempt(self, state):
        row = self.db.execute("SELECT request_json,identity_json FROM v6_job_attempts WHERE node_id=?",
                              (state["node_id"],)).fetchone()
        return json.loads(row["request_json"])["binding"], json.loads(row["identity_json"])

    def check_job(self, state, explicit):
        self.assertIn(state["status"], ("SUCCEEDED", "REUSED"))
        proof = manifest.read_manifest(self.db, state["job_id"])
        confirmed = v6_jobs.confirmed_result_identity(self.db, state["node_id"], proof)
        self.assertEqual(confirmed["exec_key"], state["exec_key"])
        for item in (*self.attempt(state), proof["admission"]):
            if explicit:
                self.assertEqual(item.get("science_contract"), {})
            else:
                self.assertNotIn("science_contract", item)
        self.check_fallback(explicit)
        return proof

    def lifecycle(self, explicit):
        self.start("return {}" if explicit else None)
        first = self.submit()
        proof = self.check_job(first, explicit)
        second = self.submit("again")
        self.assertEqual((second["status"], second["job_id"]), ("REUSED", first["job_id"]))
        self.assertEqual(self.check_job(second, explicit), proof)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        outputs = v62_outputs.published_outputs(self.db, self.run, first["job_id"])
        mean, = [o["artifact_ref"] for o in outputs if o["output_name"] == "mean.json"]
        call = self.lead()
        rows = call("gx_read_artifact", ref=mean, endpoint_offset=0)["endpoint_rows"]
        call(v6_native.DECIDE, decision={"rationale": "Measured the series.", "evidence_refs": [mean],
            "metric_refs": [f"{mean}#{r['key']}" for r in rows],
            "ops": [{"op": "close_run", "reason": "Retain the mean.", "claim_refs": [], "unresolved": []}]})
        v6_jobs.advance(self.db, self.run)
        self.assertEqual(self.db.execute("SELECT status FROM v6_goals").fetchone()[0], "CLOSED")
        self.check_fallback(explicit)
        self.db.close()
        shutil.rmtree(self.tmp / "release/plugins/installed")
        goal_plugins._restore.cache_clear()
        goal_plugins._effective_provider.cache_clear()
        with closing(store.open_store(self.tmp / "gx.db")) as fresh:
            self.assertEqual(manifest.read_manifest(fresh, first["job_id"]), proof)
            query = v62_sources.EvidenceQuery.current(fresh, self.run, "LEAD")
            self.assertEqual(query.endpoint_support(mean, "value").status, "ELIGIBLE")
            self.check_fallback(explicit)
            paths = research_report.export(fresh, self.run, self.tmp / "exports", {})
            result = json.loads(Path(paths["result"]).read_bytes())
            self.assertEqual([(r["metric_id"], r["value"]) for r in result["formal_readings"]], [("value", 3)])
            self.check_fallback(explicit)

    def test_explicit_empty_survives_reuse_cold_read_and_export(self):
        self.lifecycle(True)

    def test_no_hook_keeps_compatibility_on_reuse_cold_read_and_export(self):
        self.lifecycle(False)

    def test_empty_with_criteria_role(self):
        self.start("return {}", criteria=True)
        state = self.submit()
        proof = self.check_job(state, True)
        self.assertIn("evaluation_criteria", {row["role"] for row in proof["admission"]["inputs"]})
        altered = dict(proof["admission"])
        del altered["science_contract"]
        with self.assertRaises(SchemaInvalid):
            v6_jobs.confirmed_result_identity(self.db, state["node_id"], dict(proof, admission=altered))

    def test_nonempty_keeps_the_existing_identity_shape(self):
        declaration = {"version": "readout/1", "metric_scopes": {}}
        self.start(f"return {declaration!r}")
        state = self.submit()
        self.assertEqual(state["status"], "SUCCEEDED")
        binding, identity = self.attempt(state)
        admission = manifest.read_manifest(self.db, state["job_id"])["admission"]
        self.assertEqual(binding["science_contract"], declaration)
        self.assertEqual(admission["science_contract"], declaration)
        self.assertNotIn("science_contract", identity)
        self.check_fallback(True)

    def test_hook_failure_is_not_absence(self):
        self.start("raise ValueError('synthetic contract failure')")
        with self.assertRaisesRegex(ValueError, "synthetic contract failure"):
            self.submit()
        self.check_fallback(True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_none_result_is_invalid_and_cannot_start_a_job(self):
        self.start("return None")
        provider = goal_plugins.method(self.db, self.run, series.METHOD)
        with self.assertRaises(SchemaInvalid):
            goal_plugins.science_contract(provider, series.METHOD)
        self.assertEqual(self.submit()["status"], "FAILED")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
        self.check_fallback(True)

    def test_falsey_callable_runs_once_during_dispatch(self):
        self.start("return {}")
        provider = goal_plugins.method(self.db, self.run, series.METHOD)
        hook = MagicMock(wraps=provider.science_contract)
        hook.__bool__.return_value = False
        with patch.object(goal_plugins, "method", return_value=replace(provider, science_contract=hook)):
            self.check_job(self.submit(), True)
        hook.assert_called_once_with(series.METHOD)

    def historical_pair(self):
        self.start("return {}")
        # Same pinned package, but an older reader didn't see its empty declaration.
        provider = goal_plugins.method(self.db, self.run, series.METHOD)
        with patch.object(goal_plugins, "method", return_value=replace(provider, science_contract=None)):
            previous = self.submit()
        self.check_job(previous, False)
        # The brief for the next turn legitimately reads the old job before its new request.
        v6_goal.ensure_task(self.db, self.run)
        self.compat.reset_mock()
        self.bound.reset_mock()
        current = self.submit("current")
        self.check_job(current, True)
        return previous, current

    def test_old_missing_key_is_not_reused_for_new_empty(self):
        previous, current = self.historical_pair()
        self.assertEqual(current["status"], "SUCCEEDED")
        self.assertNotEqual(current["job_id"], previous["job_id"])
        self.assertNotEqual(current["exec_key"], previous["exec_key"])
        self.assertEqual(self.attempt(current)[1], {**self.attempt(previous)[1], "science_contract": {}})

    def test_calibration_checks_only_the_target_hook_once_and_preserves_exceptions(self):
        previous, current = self.historical_pair()
        provider = goal_plugins.method(self.db, self.run, series.METHOD)
        bindings = {"samples": self.raw}
        for label, baseline, other, match in (("missing", previous, current, False),
                                              ("empty", current, previous, True)):
            definition, sources = v6_recipes.prepare(self.db, self.run, {
                "recipe_id": "sensor-" + label, "version": "v1", "title": "Instrument baseline",
                "units": "1", "id_alignment": "same sensor", "missing_values": "reject",
                "inputs": [{"name": "samples", "artifact_ref": self.raw}],
                "nodes": [{"slot": "baseline", "node_id": baseline["node_id"]},
                          {"slot": "estimate", "node_id": other["node_id"]}],
                "calibration": {"step": "baseline", "scope": "sensor"}})
            card = v6_recipes.publish(self.db, self.run, definition, sources)
            step, = [s for s in definition["steps"] if s["slot"] == "baseline"]
            args = (self.db, self.run, step, bindings, sources["baseline"])
            # Older source displays can use compatibility. The target comparison cannot.
            self.compat.reset_mock()
            self.bound.reset_mock()
            writes = self.db.total_changes
            for error in (None, ScopeDenied("sensor inaccessible"), ValueError("invalid scale")):
                with self.subTest(source=label, error=error):
                    hook = MagicMock(wraps=provider.science_contract, side_effect=error)
                    hook.__bool__.return_value = False
                    with patch.object(goal_plugins, "method", return_value=replace(provider, science_contract=hook)):
                        if error is None:
                            self.assertIs(v6_recipes._calibration_match(*args), match)
                        else:
                            with self.assertRaises(type(error)) as raised:
                                v6_recipes._calibration_match(*args)
                            self.assertIs(raised.exception, error)
                    hook.assert_called_once_with(series.METHOD)
                    self.check_fallback(True)
                    self.assertEqual(self.db.total_changes, writes)
            plan = v6_recipes.instantiate(self.db, self.run, {
                "recipe": card["reference"], "digest": card["digest"], "inputs": bindings,
                "prefix": "probe", "branch": "local:probe", "calibration_scope": "sensor"})
            self.assertEqual(plan["calibration"]["status"], "referenced" if match else "run_on_target")
            self.assertEqual("local:probe-baseline" in {op["node"] for op in plan["ops"]}, not match)
            if match:
                self.assertEqual(plan["calibration"]["job_id"], current["job_id"])
