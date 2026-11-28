"""Count PI-requested sensor pairs using a named output of a detached CPU Job."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_final.macro.test_portable_stages import deployment
from acceptance.harness_integrity.goal.test_goal_carry import amend
from acceptance.harness_refactor.closing.test_closeout import insufficient
from acceptance.v621 import test_goal_versions
from acceptance.v622.test_close import CloseStudy, close_decision
from acceptance.v62a.interleavings_fixture import PRODUCT, draft
from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest
from acceptance.release_runtime import provision_runtime
from gx_core.plugins.catalog import package_digest


METHOD = "sensor-calibration@1"
PACKAGE = "org.example.gx.sensor-calibration@1.0.0"
QUOTE = "Count at least 3 paired voltage measurements from the target recording."
SECOND = "Separately count at least 2 pairs from the control recording."
LIMITS = {"job_submissions": 4, "worker_tasks": 20, "cpu_seconds": 240, "api_calls": 40,
          "tokens": 40000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1}


def cli(release, *args):
    return subprocess.run([sys.executable, "-B", str(release / "bin/gx-p0"), *map(str, args)],
                          env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"},
                          capture_output=True, text=True, timeout=40)


class CountStudy(CloseStudy):
    def __init__(self, work, release, rows, *, grant=True, budget=4, core=False, objective=QUOTE + " " + SECOND):
        super().__init__(work)
        self.release = release
        self.rows_in_target = rows
        self.budget = budget
        self.grant = grant
        self.core = core
        self.objective = objective

    def _start_goal(self):
        files = []
        for name, count, offset in (("target", self.rows_in_target, 10), ("control", 4, 20)):
            path = self.directory / (name + ".csv")
            path.write_text("period,reading_mV,reference_mV\n" +
                            "".join(f"trial,{offset + i},10\n" for i in range(count)))
            files.append({"path": str(path), "role": name})
        limits = {**LIMITS, "job_submissions": self.budget}
        cfg = {"input_files": files, "plugins": [PACKAGE] if self.grant else [],
               "capabilities": [METHOD] if self.grant else [], "research_modules": [],
               "run_budget": limits, "workspace_budget": limits, "turn_token_budget": 1000}
        if self.core:
            cfg["closing_terms"] = {"core_materials": [{"role": "control"}]}
        path = self.directory / "config.json"
        path.write_text(json.dumps(cfg))
        proc = cli(self.release, "research", "--state", self.state, "--run-key", "counts",
                   "--goal", self.objective, "--goal-config", path, "--research-effort", "deep",
                   "--timeout", "0.001")
        if proc.returncode != 75:
            raise AssertionError(proc.stderr + proc.stdout)

    def survey(self, *quantities, key="count-survey"):
        args = {"kind": "all"}
        if quantities:
            args["pi_quantities"] = list(quantities)
        if self.brief(self.lead).get("pi_method_scope", {}).get("status") == "pending":
            args["pi_method_scope"] = []
        return self.call(self.lead, "gx_query_catalog", args, key)

    def binding(self, position=0):
        n = (3, 2)[position]
        return {"quote": (QUOTE, SECOND)[position], "quantity_text": str(n), "minimum": n,
                "measurement": {"capability": METHOD, "inputs": [self.materials[position]],
                                "output_name": "calibration.json", "metric_id": "paired_count",
                                "unit": "pairs", "parameters": {}}}

    def count(self, index):
        branch = {"op": "open_branch", "branch": "local:record", "hypothesis": "The target has enough pairs.",
                  "alternative": "Some paired samples are missing.", "method_family": "paired voltage readings",
                  "discriminating_observation": "Count of rows with a valid reference.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 30},
                  "stop_condition": "Record the result of this measurement."}
        node = {"op": "add_node", "branch": "local:record", "node": "local:count", "capability": METHOD,
                "inputs": [self.materials[index]], "parameters": {}, "depends_on": [],
                "question": "How many observed pairs are in this recording?"}
        applied = self.call(self.lead, "gx_decide_revision", {"decision": draft(
            branch, node, watches=[{"event": "job_settled", "subject_ref": "local:count"}])}, "measure-pairs")
        measured = self.settle(applied["aliases"]["local:count"])
        job = manifest.read_manifest(self.conn, measured["job_id"])
        assert job["completion"]["status"] == "SUCCEEDED", job["completion"]
        output, = job["completion"]["outputs"]
        assert output["output_name"] == "calibration.json"
        self.next_actor("run")
        return output, measured["job_id"]

    def close(self, reason="INSUFFICIENT_DATA", key="close"):
        body = insufficient() if reason == "INSUFFICIENT_DATA" else {"decision": {
            **close_decision(), "stop_reason": reason}}
        return self.call(self.lead, "gx_decide_revision", body, key)


class CountProgress(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.work = Path(cls.temp.name)
        cls.release = cls.work / "release"
        provision_runtime(PRODUCT, cls.release)
        for dirname in ("bin", "gx-h"):
            shutil.copytree(PRODUCT / dirname, cls.release / dirname, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "var", "tests"))
        interpreter = cls.release / ".venv/bin"
        interpreter.mkdir(parents=True)
        for name in ("python", "python3"):
            (interpreter / name).symlink_to(sys.executable)
        # The example CPU worker already emits the observed per-period paired count.
        # Add its metric declaration to a private installation; source bytes stay pinned.
        package = cls.work / "instrument"
        shutil.copytree(PRODUCT / "examples/plugins/sensor_calibration", package)
        card = package / "methods/calibration.json"
        descriptor = json.loads(card.read_bytes())
        output, = descriptor["manifest"]["outputs"]
        output.update(nature="analysis", source_roles=["samples"], media_type="application/json", metric_specs={
            "paired_count": {"reader": "json/1", "op": "integer/1", "pointer": "/periods/0/n",
                             "unit": "pairs", "places": 0, "scope": {"input_sha256": "/input_sha256"}}})
        card.write_text(json.dumps(descriptor))
        result = cli(cls.release, "plugin", "install", package, "--sha256", package_digest(package))
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def setUp(self):
        self.enterContext(deployment(self.release))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def start(self, n, **settings):
        return self.enterContext(CountStudy(self.directory, self.release, n, **settings))

    def test_fixture_real_job_has_declared_count(self):
        s = self.start(3)
        s.survey()
        event, = s.rows("SELECT kind,payload_json FROM events WHERE kind='research.pi.quantities'")
        self.assertEqual(json.loads(event["payload_json"])["interpretation"], "no_count_declared_by_lead")
        output, _ = s.count(0)
        data = ArtifactService(s.conn).read_json(output["artifact_ref"])
        self.assertEqual(data["periods"][0]["n"], 3)

    def test_fulfilled_exact_job_does_not_prompt(self):
        s = self.start(3)
        s.survey(s.binding())
        output, _ = s.count(0)
        self.assertEqual(ArtifactService(s.conn).read_json(output["artifact_ref"])["periods"][0]["n"], 3)
        result = s.close()
        self.assertIn("decision_ref", result)
        self.assertFalse(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'"))

    def test_partial_count_reports_exact_evidence_and_remaining_work(self):
        s = self.start(2)
        s.survey(s.binding())
        output, job = s.count(0)
        result = s.close(reason="SCIENTIFIC_COMPLETION")
        self.assertEqual(result["outcome"], "pi_commitments_available")
        requirement, = result["quantitative_commitments"]
        self.assertEqual((requirement["observed"], requirement["minimum"], requirement["unit"]),
                         (2, 3, "pairs"))
        self.assertIn(output["artifact_ref"], requirement["evidence"])
        self.assertEqual(requirement["capability"], METHOD)
        closure = s.close(reason="SCIENTIFIC_COMPLETION", key="accept-partial")
        self.assertIn("decision_ref", closure)
        if trace := os.environ.get("GX_COUNT_PROGRESS_TRACE"):
            saved = manifest.read_manifest(s.conn, job)
            evidence = {"run_id": s.run_id, "job_id": job, "manifest_hash": saved["manifest_hash"],
                        "source_refs": [item["artifact_ref"] for item in saved["admission"]["inputs"]],
                        "output": output, "close_advice": result, "accepted_close": closure["decision_ref"]}
            Path(trace).write_text(json.dumps(evidence, indent=2) + "\n")
        self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'")), 1)

    def test_unrelated_count_cannot_satisfy_target_recording(self):
        s = self.start(3)
        s.survey(s.binding())
        output, _ = s.count(1)
        original = ArtifactService(s.conn).read_json(output["artifact_ref"])
        self.assertEqual(original["periods"][0]["n"], 4)
        result = s.close()
        self.assertEqual(result["outcome"], "pi_commitments_available")
        target, = result["quantitative_commitments"]
        self.assertEqual(target["measurement_status"], "no_matching_verified_output")
        self.assertEqual(target["observed"], 0)
        self.assertNotIn(output["artifact_ref"], target["evidence"])

    def test_tampered_count_is_never_credited(self):
        s = self.start(3)
        s.survey(s.binding())
        output, _ = s.count(0)
        path = ArtifactService(s.conn).path_of(output["artifact_ref"])
        data = json.loads(path.read_bytes())
        self.assertEqual(data["periods"][0]["n"], 3)
        data["periods"][0]["n"] = 90
        path.write_text(json.dumps(data))
        result = s.close()
        self.assertEqual(result["outcome"], "pi_commitments_available")
        target, = result["quantitative_commitments"]
        self.assertEqual(target["measurement_status"], "no_matching_verified_output")
        self.assertEqual(target["observed"], 0)
        self.assertNotIn(output["artifact_ref"], target["evidence"])

    def test_incremental_binding_on_first_turn_combines_material_and_quantities(self):
        s = self.start(2, core=True)
        initial = s.survey(s.binding())
        added = s.survey(s.binding(1), key="add-control-count")
        repeated = s.survey(s.binding(), key="repeat-target-count")
        self.assertEqual([len(r["pi_quantity_scope"]["bindings"]) for r in (initial, added, repeated)], [1, 2, 2])
        self.assertEqual(initial["survey_event"], added["survey_event"])
        self.assertEqual(added, repeated)
        self.assertEqual(s.survey(s.binding()), initial)
        self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.pi.quantities'")), 2)
        result = s.close()
        self.assertEqual(result["outcome"], "core_evidence_available")
        self.assertEqual([row["ref"] for row in result["materials"]], [s.materials[1]])
        rows = result["quantitative_commitments"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(row["minimum"] for row in rows), [2, 3])
        self.assertTrue(all(row["observed"] == 0 for row in rows))
        self.assertIn("decision_ref", s.close(key="accept-both"))
        self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'")), 1)

    def test_bound_count_remains_actionable_after_format_only_pi_edit(self):
        s = self.start(2)
        s.survey(s.binding())
        with patch.object(test_goal_versions, "PRODUCT", self.release):
            amend(s, 2, "Format the results in a table.")
        s.next_actor("run")
        # A later catalog survey need not repeat the original PI clause.
        s.survey(key="current-catalog")
        result = s.close()
        requirement, = result["quantitative_commitments"]
        self.assertEqual((requirement["minimum"], requirement["unit"], requirement["observed"]), (3, "pairs", 0))
        self.assertEqual(result["goal_version"], 2)

    def test_named_count_survives_retained_clause_and_stays_withdrawn_after_reinstatement(self):
        s = self.start(2)
        item = {"item_id": "target_count", "item_type": "quantitative_commitment", "expected_version": 0,
                "value": QUOTE}
        def edit(version, value):
            with patch.object(test_goal_versions, "PRODUCT", self.release):
                amend(s, version, f"Instrument report, revision {version}.",
                      [{**item, "expected_version": version - 2, "value": value}])
            s.next_actor("run")

        edit(2, QUOTE)
        clause = {**s.binding(), "item_id": item["item_id"]}
        original, = s.survey(clause, key="count")["pi_quantity_scope"]["bindings"]
        edit(3, QUOTE + " Present the numbers in a table.")
        self.assertEqual(s.brief(s.lead)["pi_quantity_scope"]["bindings"], [original])
        for index, replay in enumerate((clause, {**clause, "source_version": 1})):
            retained = s.survey(replay, key=f"repeat-{index}")["pi_quantity_scope"]["bindings"]
            self.assertEqual(retained, [original])
        edit(4, None)
        self.assertEqual(s.brief(s.lead)["pi_quantity_scope"]["bindings"], [])
        edit(5, QUOTE)
        self.assertEqual(s.brief(s.lead)["pi_quantity_scope"]["bindings"], [])
        fresh, = s.survey(clause, key="renew")["pi_quantity_scope"]["bindings"]
        self.assertNotEqual(fresh["id"], original["id"])
        self.assertEqual(fresh["source_version"], 4)
        edit(6, "Count at least 7 paired voltage measurements from the target recording.")
        self.assertEqual(s.brief(s.lead)["pi_quantity_scope"]["bindings"], [])

    def test_missing_inputs_no_advisory(self):
        s = self.start(2)
        proposal = s.binding()
        proposal["measurement"]["inputs"] = []
        s.survey(proposal)
        self.assertIn("decision_ref", s.close())
        self.assertEqual(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'"), [])

    def test_unbound_request_no_tool_no_advisory(self):
        s = self.start(2, grant=False)
        proposal = s.binding()
        del proposal["measurement"]
        s.survey(proposal)
        self.assertIn("decision_ref", s.close())
        self.assertEqual(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'"), [])

    def test_exhausted_job_budget_no_advisory(self):
        s = self.start(2, budget=1)
        s.survey(s.binding())
        output, _ = s.count(1)
        self.assertTrue(output["artifact_ref"])
        self.assertEqual(s.rows("SELECT status FROM jobs"), [{"status": "SUCCEEDED"}])
        self.assertIn("decision_ref", s.close())
        self.assertEqual(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'"), [])

    def test_withdrawn_method_no_advisory(self):
        s = self.start(2)
        s.survey(s.binding())
        off = cli(s.release, "capabilities", "--state", s.state, "--run-id", s.run_id,
                  "--disable", METHOD, "--revision", "0", "--request-id", "stop-calibration")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertNotIn(METHOD, json.loads(off.stdout)["active"])
        s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "renew-after-disable")
        s.next_actor("run")
        self.assertIn("decision_ref", s.close())
        self.assertEqual(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'"), [])

    def test_new_binding_racing_prepared_close_cannot_disappear(self):
        from gx_core.errors import StaleRevision
        from gx_core.p0 import v6_decisions

        s = self.start(2)
        s.survey()
        prepare = v6_decisions.prepare

        def after_prepare(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            s.survey(s.binding(), key="newly-bound")
            return prepared

        with patch.object(v6_decisions, "prepare", side_effect=after_prepare):
            try:
                response = s.close()
            except StaleRevision:
                response = None
        self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "OPEN"}], response)
        if response is None:
            response = s.close(key="after-binding")
        self.assertEqual(response.get("outcome"), "pi_commitments_available")
        self.assertEqual(response["quantitative_commitments"][0]["observed"], 0)
        self.assertIn("decision_ref", s.close(key="informed-close"))
        self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'")), 1)

    def test_post_result_rebinding_cannot_credit_another_recording(self):
        from gx_core.errors import GxError

        s = self.start(3)
        target = s.binding()
        s.survey(target)
        wrong, _ = s.count(1)
        replacement = {**target, "measurement": {**target["measurement"], "inputs": [s.materials[1]]}}
        with self.assertRaises(GxError):
            s.survey(replacement, key="replace-target-by-observed-control")
        result = s.close()
        requirement, = result["quantitative_commitments"]
        self.assertEqual(requirement["observed"], 0)
        self.assertNotIn(wrong["artifact_ref"], requirement["evidence"])

    def test_quantity_without_measure_can_gain_its_first_binding(self):
        s = self.start(3)
        target = s.binding()
        s.survey({name: value for name, value in target.items() if name != "measurement"})
        s.survey(target, key="identify-method")
        result = s.close()
        requirement, = result["quantitative_commitments"]
        self.assertEqual((requirement["minimum"], requirement["observed"], requirement["capability"]), (3, 0, METHOD))

    def test_quantity_token_must_match_the_pi_number_and_quote(self):
        from gx_core.errors import GxError

        clauses = ("Count at least 13 target pairs.", "Count at least 30 control pairs.",
                   "Measure for at least 3.5 minutes.")
        s = self.start(4, objective=" ".join(clauses))
        s.survey()
        for number, words in enumerate((*clauses, "3", "Count the first 3 time windows.")):
            with self.subTest(words=words), self.assertRaises(GxError):
                s.survey({**s.binding(), "quote": words}, key=f"wrong-{number}")
        s.survey({**s.binding(), "quote": clauses[0], "quantity_text": "13", "minimum": 13}, key="exact-13")
        reply = s.close()
        requirement, = reply["quantitative_commitments"]
        self.assertEqual(requirement["minimum"], 13)
