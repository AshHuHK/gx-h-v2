"""Transfer a performed two-stage public USGS analysis to an independent workspace."""
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from acceptance.harness_integrity.holdout import test_holdout as rainfall
from acceptance.harness_final.macro import test_portable_stages as stages
from acceptance.v62a.interleavings_fixture import PRODUCT, draft
from gx_core.artifacts import ArtifactService
from gx_core.errors import GxError
from gx_core.p0 import manifest, research_joins, v62_outputs


class WorkspaceTransfer(unittest.TestCase):
    def cli(self, *args, allowed=(0,)):
        command = [sys.executable, "-B", str(self.release / "bin/gx-p0"), *map(str, args)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30,
                                env={**os.environ, "GX_CODEX_OFFLINE": "1"})
        self.assertIn(result.returncode, allowed, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.returncode in (0, 75) else result.stderr

    def start(self, directory, series):
        directory.mkdir()
        original = PRODUCT / "acceptance/harness_refactor/field/hydro" / series
        data = json.loads((original / "discharge.json").read_bytes())
        raw = (original / "usgs.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), data["raw_sha256"])
        stations = {r["sourceInfo"]["siteCode"][0]["value"]:r for r in json.loads(raw)["value"]["timeSeries"]}
        first = stations[data["channels"][0]]
        self.assertEqual(first["variable"]["unit"]["unitCode"], "ft3/s")
        inputs = []
        for day, role in enumerate(("development", "holdout")):
            lo, hi = day * 1440, (day + 1) * 1440
            measured_date = str(date.fromisoformat(data["window_dates"][0]) + timedelta(days=day))
            rows = [r for r in data["intervals"] if lo <= r["start"] < r["end"] <= hi]
            self.assertEqual({r["channel"] for r in rows}, set(data["channels"]))
            recording = {**data, "window_minutes": [lo, hi], "window_dates": [measured_date, measured_date],
                         "trial": "USGS daily discharge " + measured_date, "intervals": rows}
            observed, = [v for v in first["values"][0]["value"] if v["dateTime"][:10] == measured_date]
            self.assertIn("A", observed["qualifiers"])
            self.expected[recording["trial"]] = float(Decimal(observed["value"]) * Decimal("28.316846592") * 86400)
            file = directory / (role + ".json")
            file.write_text(json.dumps(recording))
            inputs.append({"role": role, "path": str(file)})
        budget = {"job_submissions": 6, "cpu_seconds": 360, "api_calls": 28, "tokens": 56000,
                  "worker_tasks": 20, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1}
        config = {"project": "gauge-" + series, "capabilities": ["discharge-marginal@1"],
                  "plugins": ["org.gx.hydro-marginal@1.0.0"], "research_modules": ["ad_hoc@1"],
                  "input_files": inputs, "turn_token_budget": 1000, "run_budget": budget,
                  "workspace_budget": budget}
        cfg = directory / "config.json"
        cfg.write_text(json.dumps(config))
        result = self.cli("research", "--state", directory / "state", "--goal",
                          "Compare the volumes in the two daily USGS station records.",
                          "--run-key", "gauge-" + series, "--goal-config", cfg, "--research-effort", "deep",
                          "--timeout", "0.000001", allowed=(75,))
        return result["run_id"]

    @contextmanager
    def study(self, path, rid):
        with rainfall.RainfallScenario(path, reopen=True) as s:
            rainfall.macro.NativeMacro._bind(self, s, rid)
            yield s

    def jobs(self, s):
        result = []
        for row in s.rows("SELECT job_id FROM jobs WHERE run_id=? ORDER BY rowid", s.run_id):
            job = row["job_id"]
            sealed = manifest.read_manifest(s.conn, job)
            self.assertEqual(sealed["completion"]["status"], "SUCCEEDED")
            out, = v62_outputs.published_outputs(s.conn, s.run_id, job)
            data = ArtifactService(s.conn).read_json(out["artifact_ref"])
            self.assertAlmostEqual(data["left_L"], self.expected[data["trial"]], delta=1e-5)
            result.append(dict(job=job, manifest_sha256=sealed["manifest_hash"], output=out["artifact_ref"],
                               input_sha256=data["input_sha256"], measured_L=data["left_L"], trial=data["trial"]))
        return result

    @staticmethod
    def branch():
        return dict(op="open_branch", branch="local:station", hypothesis="The first station's daily volumes differ.",
                    alternative="The two daily volumes agree.", method_family="USGS approved daily discharge",
                    discriminating_observation="Compare station volumes calculated from daily mean discharge.",
                    budget_limits={"job_submissions": 4, "cpu_seconds": 240}, stop_condition="Measure both days.")

    def source_procedure(self, s, helper):
        branch = self.branch()
        nodes = {}
        for i, slot in enumerate(("screen", "evaluate")):
            alias = "local:" + slot
            op = dict(op="add_node", node=alias, branch=branch["branch"], capability=helper.method,
                      question="What daily volume is implied by the first station's mean discharge?",
                      depends_on=list(nodes.values()), inputs=[s.materials[i]], parameters={})
            decision = draft(*([branch] if i == 0 else []), op,
                             watches=[{"event":"job_settled", "subject_ref":alias}])
            planned = s.call(s.lead, "gx_decide_revision", {"decision":decision}, "measure-" + slot)
            nodes[slot] = planned["aliases"][alias]
            branch["branch"] = planned["aliases"].get(branch["branch"], branch["branch"])
            s.settle(nodes[slot])
            s.next_actor("run")
        opened, selected = helper.open_reviewer(s, s.materials[0], "review")
        watch = dict(key="review", question="Did the reviewer identify the discharge records?", mode="all",
                     ports=[{"slot":"review", "alternatives":[{"module_instance_id":opened["module_instance_id"],
                                                                "output_name":"report"}]}])
        s.call(s.lead, "gx_watch_join", watch, "watch-review")
        s.call(s.lead, "gx_decide_revision", {"decision":draft()}, "await-review")
        child = s.bind(opened["task_id"])
        s.call(child, "gx_read_artifact", {"ref":s.materials[0]}, "inspect-first-day")
        report = s.report(child, s.materials[0], text="The first April record identifies the daily interval and both gauges.")["report_ref"]
        s.next_actor("run")
        procedure = dict(helper.recipe(s, nodes, selected), recipe_id="daily-gauge-volume", title="Compare daily gauge volumes",
                         units="litres", decision_points=[{"step":"evaluate", "output":"marginal.json",
                         "question":"What do the two locally measured daily volumes support?"}])
        return s.call(s.lead, "gx_save_recipe", procedure, "save-gauge"), report

    def interpret(self, s, jobs, report, key):
        # A Lead created at the first Job settlement owns a frozen evidence snapshot.
        # Resolve that genuine intermediate turn before consuming the later outcome.
        lead = s.next_actor("run")
        observed = []
        for index in range(3):
            visible = set(json.loads(s.rows("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?",
                                           lead.task_id)[0]["visible_refs_json"]))
            evidence = [j["output"] for j in jobs if j["output"] in visible]
            for output in evidence:
                if output not in observed:
                    actual = s.call(lead, "gx_read_artifact", {"ref":output}, key+"-inspect-"+str(len(observed)))
                    expected, = [j["measured_L"] for j in jobs if j["output"] == output]
                    self.assertEqual(actual["left_L"], expected)
                    observed.append(output)
            if jobs[-1]["output"] in visible and report in visible:
                s.call(lead, "gx_read_artifact", {"ref":report}, key+"-inspect-review")
                decision = draft(evidence=[*evidence, report])
                decision["rationale"] = (f"The first gauge recorded {jobs[0]['measured_L']:.2f} L on the first day "
                                         f"and {jobs[1]['measured_L']:.2f} L on the second. The review identifies the gauges.")
                return s.call(lead, "gx_decide_revision", {"decision":decision}, key+"-interpret")["decision_ref"]
            s.call(lead, "gx_decide_revision", {"decision":draft(evidence=evidence)}, key+"-await-"+str(index))
            lead = s.next_actor("run")
        self.fail("The Lead did not receive both settled measurements and the joined report")

    def test_two_workspaces_rebind_jobs_module_and_join(self):
        work = (Path(os.environ["GX_RECIPE_TRANSFER_WORK"]) if os.environ.get("GX_RECIPE_TRANSFER_WORK")
                else Path(self.enterContext(TemporaryDirectory())))
        work.mkdir(parents=True, exist_ok=True)
        self.release = stages.hydro_release(work)
        self.expected = {}
        self.enterContext(stages.deployment(self.release))
        source, target = work / "source", work / "target"
        a, b = self.start(source, "a"), self.start(target, "b")
        source_state, target_state = source / "state", target / "state"
        self.assertFalse((source_state / "gx.db").samefile(target_state / "gx.db"))
        helper = rainfall.RainfallHoldout()
        with self.study(source, a) as s:
            saved, report = self.source_procedure(s, helper)
            source_jobs = self.jobs(s)
            self.assertEqual(len(source_jobs), 2)
            source_input = list(s.materials)
            source_decision = self.interpret(s, source_jobs, report, "april")
        ref, sha = saved["reference"], saved["digest"]
        with self.study(target, b) as s:
            self.assertEqual(s.rows("SELECT run_id FROM runs"), [{"run_id": b}])
            capabilities = s.rows("SELECT capabilities_json FROM v6_goals WHERE run_id=?", b)
            with self.assertRaises(GxError):
                s.call(s.lead, "gx_query_catalog", {"kind": "recipe", "reference": ref}, "before-transfer")
            s.call(s.lead, "gx_decide_revision", {"decision":draft()}, "wait-for-procedure")
        package = self.cli("recipe", "export", "--state", source_state, "--recipe", ref)
        self.assertEqual(package["recipes"][-1]["source_run"], a)
        original = package["recipes"][-1]["sources"]
        self.assertEqual({v["job_id"] for v in original["steps"].values()}, {r["job"] for r in source_jobs})
        self.assertEqual(original["macro"]["modules"]["review"]["report_ref"], report)
        self.assertGreater(original["macro"]["outcome_event"], original["macro"]["registered_event"])
        transfer_file = work / "performed-recipe.json"
        transfer_file.write_text(json.dumps(package, indent=2))
        import_args = ["recipe", "import", "--state", target_state, "--manifest", transfer_file]
        self.assertIn("digest", self.cli(*import_args, "--sha256", "0"*64, allowed=(1,)).lower())
        receipt = self.cli(*import_args, "--sha256", package["sha256"])
        self.assertEqual(self.cli(*import_args, "--sha256", package["sha256"]), receipt)
        with self.study(target, b) as s:
            visible = s.call(s.lead, "gx_query_catalog", {"kind": "recipe", "reference": ref}, "discover")
            self.assertEqual((visible["spec"]["digest"], visible["spec"]["status"]), (sha, "available"))
            args = helper.request(s, saved)
            self.assertFalse(set(s.materials) & set(source_input))
            instance = s.call(s.lead, "gx_instantiate_recipe", dict(args, adopt=True), "bind-june")
            self.assertEqual(instance["digest"], sha)
            self.assertEqual(instance["evaluation"]["classification"], "exploratory")
            module, = instance["module_calls"]
            budget = {"api_calls":2, "tokens":2000, "worker_tasks":2}
            opened = s.call(s.lead, module["tool"], {**module["arguments"], "sub_budget":budget}, "commission")
            by_stage = {op["recipe_decision"]["step"]:op for op in instance["ops"]}
            first, second = by_stage["screen"], by_stage["evaluate"]
            self.assertEqual(second["depends_on"], [first["node"]])
            graph = draft(self.branch(), first, second,
                          watches=[{"event":"job_settled", "subject_ref":second["node"]}])
            inserted = s.call(s.lead, "gx_decide_revision", {"decision": graph}, "accept-stages")
            s.settle(inserted["aliases"][second["node"]])
            child = s.bind(opened["task_id"])
            s.call(child, "gx_read_artifact", {"ref":s.materials[0]}, "read-new-record")
            new_report = s.report(child, s.materials[0], text="The supplied June discharge intervals identify two local stations.")["report_ref"]
            s.advance()
            joint, = s.rows("SELECT json_extract(payload_json,'$.key') AS key FROM events WHERE run_id=? AND kind=?",
                            b, research_joins.REGISTERED)
            joined = research_joins.lookup(s.conn, b, joint["key"])
            self.assertEqual(joined["state"], "SATISFIED")
            self.assertIn(new_report, json.dumps(joined["outcome"]))
            target_jobs = self.jobs(s)
            self.assertEqual(len(target_jobs), 2)
            self.assertFalse({r["job"] for r in target_jobs} & {r["job"] for r in source_jobs})
            self.assertFalse({r["input_sha256"] for r in target_jobs} & {r["input_sha256"] for r in source_jobs})
            decision = self.interpret(s, target_jobs, new_report, "june")
            self.assertEqual(s.rows("SELECT capabilities_json FROM v6_goals WHERE run_id=?", b), capabilities)
            self.assertEqual(s.rows("SELECT run_id FROM runs"), [{"run_id": b}])
            self.assertEqual(s.rows("SELECT reference FROM v6_saved_recipes"), [])
            import_event, = s.rows("SELECT event_id FROM events WHERE kind='research.recipe.imported' AND subject_id=?", ref)
            proof = {"transport":"SCRIPTED_CALLBACK", "network_requests":0, "model_inference":0,
                     "source":{"run_id":a, "state":str(source_state), "inputs":source_input, "jobs":source_jobs,
                               "provenance":original, "decision":source_decision}, "recipe":ref, "digest":sha, "manifest_sha256":package["sha256"],
                     "target":{"run_id":b, "state":str(target_state), "inputs":s.materials, "catalog":visible["spec"]["status"],
                               "import_event":import_event["event_id"], "methods":json.loads(capabilities[0]["capabilities_json"]),
                               "evaluation":instance["evaluation"], "jobs":target_jobs, "module":opened["module_instance_id"], "report":new_report,
                               "join":joined, "decision":decision}}
        if path := os.environ.get("GX_RECIPE_TRANSFER_RECEIPT"):
            Path(path).write_text(json.dumps(proof, indent=2) + "\n")
