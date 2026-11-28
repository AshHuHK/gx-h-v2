"""The first-turn PI minimum counts distinct instrument channels from two producing Jobs."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_integrity.cohort.test_measured import HERE, install_release
from acceptance.harness_integrity.goal.test_count_progress import LIMITS, cli
from acceptance.harness_integrity.goal.test_goal_carry import amend
from acceptance.v621 import test_goal_versions
from acceptance.v622.test_close import CloseStudy, close_decision
from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.p0 import candidate_cohort, v62_outputs
from gx_core.plugins import cli as plugin_cli
from gx_core.plugins.catalog import package_digest


QUOTES = ["Require at least 51 distinct instrument channels.", "Aim for at least 55 distinct instrument channels."]


class ChannelStudy(CloseStudy):
    def __init__(self, directory, release):
        super().__init__(directory)
        self.release = release

    def _start_goal(self):
        inputs = []
        for route, channels in (("north", range(1, 31)), ("south", range(25, 55))):
            target = self.directory / (route + ".json")
            target.write_text(json.dumps({"route": route, "channels": list(channels), "tiles": []}))
            inputs.append({"role": route, "path": str(target)})
        cfg = self.directory / "inputs.json"
        cfg.write_text(json.dumps({"plugins": ["org.example.channel-plan@1.0.0"], "capabilities": ["channel-plan@1"],
            "capability_collections": [], "research_modules": [], "input_files": inputs,
            "run_budget": LIMITS, "workspace_budget": LIMITS, "turn_token_budget": 1000}))
        question = self.directory / "question.txt"
        question.write_text(" ".join(QUOTES))
        result = cli(self.release, "research", "--state", self.state, "--run-key", "instrument-projection",
                     "--goal-file", question, "--goal-config", cfg, "--timeout", "0.001")
        if result.returncode != 75:
            raise AssertionError(result.stdout + result.stderr)


class FirstTurnCohort(unittest.TestCase):
    def test_combined_issued_channels_against_two_first_turn_pi_minima(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release = install_release(self, folder).parents[1]
        source = HERE / "channel_fixture"
        plugin_cli._install(source, package_digest(source), config.HARNESS_ROOT / "plugins/installed",
                            config.CONFIG_DIR / "workflow_packages.json")
        with ChannelStudy(folder / "study", release) as s:
            measure = {"capability": "channel-plan@1", "inputs": [s.materials[0]], "parameters": {},
                       "output_name": "channels.json", "metric_id": "gx.cohort.unique_entities_generated", "unit": "entities"}
            clauses = [{"quote": quote, "minimum": n, "quantity_text": str(n), "measurement": measure}
                       for quote, n in zip(QUOTES, (51, 55))]
            args = {"kind": "all", "pi_quantities": clauses}
            if s.brief(s.lead).get("pi_method_scope", {}).get("status") == "pending":
                args["pi_method_scope"] = []
            first = s.call(s.lead, "gx_query_catalog", args, "first")
            first_turn = s.lead.turn
            self.assertEqual([b["minimum"] for b in first["pi_quantity_scope"]["bindings"]], [51, 55])
            ops = [{"op": "open_branch", "branch": "local:channels", "hypothesis": "The plans overlap.",
                    "alternative": "Every issued channel is distinct.", "method_family": "channel planning",
                    "discriminating_observation": "Count unique channel descriptors.",
                    "stop_condition": "Publish both plans.", "budget_limits": {"cpu_seconds": 40, "job_submissions": 2}}]
            for name, material in zip(("north", "south"), s.materials):
                ops.append({"op": "add_node", "branch": "local:channels", "node": "local:" + name,
                            "capability": "channel-plan@1", "inputs": [material], "parameters": {},
                            "question": "Which channels were issued?"})
            applied = s.call(s.lead, "gx_decide_revision", {"decision": {"rationale": "Run the two plans.",
                             "ops": ops, "evidence_refs": s.materials}}, "plans")
            producing = []
            jobs = []
            for name in ("north", "south"):
                job = s.settle(applied["aliases"]["local:" + name])["job_id"]
                publication, = v62_outputs.published_outputs(s.conn, s.run_id, job)
                producing.append(publication)
                jobs.append(job)
            refs = [p["artifact_ref"] for p in producing]
            self.assertEqual(candidate_cohort.generated_progress(s.conn, s.run_id, {refs[0]}), (30, [refs[0]], []))
            damaged = ArtifactService(s.conn).path_of(refs[1])
            original = damaged.read_bytes()
            try:
                damaged.write_bytes(b"damaged fixture")
                self.assertEqual(candidate_cohort.generated_progress(s.conn, s.run_id, set(refs)),
                                 (30, [refs[0]], [jobs[1]]))
            finally:
                damaged.write_bytes(original)
            with patch.object(test_goal_versions, "PRODUCT", release):
                amend(s, 2, "Present each station on a separate line.")
            actor = s.next_actor("run")
            self.assertEqual(s.brief(actor)["pi_quantity_scope"]["bindings"], first["pi_quantity_scope"]["bindings"])
            overview = {"kind": "all"}
            if s.brief(actor).get("pi_method_scope", {}).get("status") == "pending":
                overview["pi_method_scope"] = []
            s.call(actor, "gx_query_catalog", overview, "current")
            request = {"decision": {**close_decision(), "stop_reason": "SCIENTIFIC_COMPLETION"}}
            result = s.call(actor, "gx_decide_revision", request, "close")
            self.assertEqual(result.get("outcome"), "pi_commitments_available", result)
            deficient, = result["quantitative_commitments"]
            self.assertEqual((deficient["observed"], deficient["minimum"], deficient["remaining"]), (54, 55, 1))
            self.assertEqual(set(deficient["evidence"]), {p["artifact_ref"] for p in producing})
            closure = s.call(actor, "gx_decide_revision", request, "close-with-limit")
            self.assertIn("decision_ref", closure)
            self.assertEqual(len(s.rows("SELECT 1 FROM jobs")), 2)
            self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'")), 1)
            if path := os.environ.get("GX_PI_COHORT_TRACE"):
                Path(path).write_text(json.dumps({"run_id": s.run_id, "first_turn": first_turn,
                    "opening_bindings": first["pi_quantity_scope"], "generation_batches": producing,
                    "close_advice": result, "accepted_close": closure["decision_ref"]}, indent=2) + "\n")
