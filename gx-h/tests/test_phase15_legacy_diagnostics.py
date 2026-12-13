"""Characterize three pinned legacy validators. No reader, network or Job is started."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import harness_policy, prerequisites, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class LegacyDiagnostics(unittest.TestCase):
    def test_real_goal_preflight_with_missing_material_bad_value_and_wrong_document(self):
        # Each installed callback raises bare ValueError. This documents the migration
        # gap without ever deriving a material-retry decision from its free text.
        cases = [
            ("arxiv-search@1", "arxiv-search@1", {"query": "rain gauges"}),
            ("scholarly-search@1", "scholarly-search@1", {"query": "rain gauges"}),
            ("literature-page@2", "literature-query@2", {"action": "next"}),
        ]
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline test")))
        spec = {"mode": "goal", "project": "legacy-diagnostics", "objective": "Check local sources.",
                "research_effort": "medium",
                "plugins": ["org.gx.arxiv-sources@1.0.0", "org.gx.scholarly-sources@1.0.0",
                            "org.gx.publication-discovery@1.1.0"],
                "capabilities": [cap for cap, _, _ in cases], "research_modules": []}
        # In the current harness the operation probe runs before the callback.
        for current in (False, True):
            db = self.enterContext(closing(store.open_store(tmp / f"goal-{current}.db")))
            settings = dict(spec, harness_policy=harness_policy.VERSION) if current else spec
            run = v6_goal.start(db, settings, run_key="preflight", current=None)["run_id"]
            self.assertEqual(harness_policy.current(db, run), current)
            call = bind_native_fixture(db, run, tmp)
            for capability, _, params in cases:
                op = dict(op="add_node", node="local:n", branch="local:sample", capability=capability,
                          inputs=[], parameters=params, depends_on=[], question="Check the source.")
                with self.subTest(capability=capability, current=current), self.assertRaises(SchemaInvalid) as exc:
                    v6_decisions.adopt(db, **dict(call, call_id=capability), decision=draft(branch(), op))
                details = exc.exception.details
                if current:
                    self.assertEqual(details["reason"], "prerequisite_missing")
                    receipt = details["prerequisite_receipt"]
                    role = "snapshot" if capability == "literature-page@2" else "source"
                    self.assertEqual(receipt["missing_prerequisite"]["role"], role)
                    self.assertIn("available_materials", receipt)
                    self.assertIn("conversion_entries", receipt)
                else:
                    self.assertTrue(details["unclassified_callback"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

        # Isolate direct validation on the current Run from adoption and its probes.
        sample = ArtifactService(db).publish_bytes(
            namespace=run + "/samples", rel_path="wrong.json", kind="json", run_id=run,
            actor="fixture", origin="INGEST", media_type="application/json",
            data=b'{"schema":"fixture.wrong/1"}', provenance={}).artifact_ref
        for capability, upstream, params in cases:
            def validate(refs, values):
                spec = dict(capability=capability, inputs=refs, parameters=values,
                            depends_on=["prior"], branch="test", node="hypothetical")
                v6_jobs.validate_node(db, run, spec, node_ids={"prior": upstream})

            with self.subTest(capability=capability, scenario="control"):
                validate(["prior"], params)
            for scenario, refs, values in (("missing", [], params), ("parameter", ["prior"], dict.fromkeys(params, "")),
                                           ("wrong_document", [sample], params)):
                with self.subTest(capability=capability, scenario=scenario):
                    with self.assertRaises(SchemaInvalid) as rejected:
                        validate(refs, values)
                    error = rejected.exception
                    self.assertEqual(error.details["validation_stage"], "validate")
                    self.assertIs(error.details.get("unclassified_callback"), True)
                    self.assertFalse(prerequisites.is_prerequisite_error(error))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
