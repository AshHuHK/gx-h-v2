"""Scripted transport, real method, evidence, native callbacks and decision adoption."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v6.export import capture
from acceptance.v6.project_window import Capture
from acceptance.v621 import test_claim_publication as publication
from acceptance.v62a.interleavings_fixture import branch, draft
from gx_core.errors import ScopeDenied
from gx_core.hostobs.app_server_client import ReceivedMessage
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, harness_policy, manifest, v6_claims, v6_goal, v62_sources
from gx_core.persistence import store
from tests import test_v62_outputs as fixture
from tests.scripted_read_transport import ConfirmedCloseStudy
from tests.test_v6_prospective_jobs import instrument_package


DIFFERENCES = """import json
from pathlib import Path
x = json.loads(Path(INPUTS[0]['path']).read_text())['readings']
Path(OUTPUT_PATH).write_text(json.dumps(dict(deltas=[b-a for a,b in zip(x,x[1:])])))
"""


class ClaimStudy(unittest.TestCase):
    opening_observation = False

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(fixture, "FIXTURE", instrument_package(self.work, False)))
        state = self.work / "state"
        options = {}
        if self.opening_observation:
            descriptor = self.work / "acquisition.json"
            descriptor.write_text(json.dumps(fixture.acquired("sensor")))
            options["material_acquisitions"] = {"0": str(descriptor)}
        with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
            self.run_id, self.source = fixture.start_series_goal(self, conn, self.work, effort="medium",
                extra_spec=dict(objective="Compare the mean to a reference and test persistence.",
                                discovery_policy=capability_views.DISCOVERY_POLICY,
                                harness_policy=harness_policy.VERSION, **options))
            if not self.opening_observation:
                v6_goal.record_observation(conn, self.run_id, self.source, source="sensor",
                                           acquisition=fixture.acquired("sensor"))
        self.s = self.enterContext(ConfirmedCloseStudy(self.work, reopen=True))
        self.db = self.s.conn
        self.next_lead()
        pending = self.s.brief(self.lead).get("pi_method_scope", {}).get("status") == "pending"
        self.call("gx_query_catalog", {"kind": "all", **({"pi_method_scope": []} if pending else {})}, "catalog")
        self.raw = self.s.read_json_artifact(self.lead, self.source, "read")["readings"]
        self.base = dict(level="insufficient", statement="Persistence is unresolved.", scope=fixture.SCOPE,
                         criteria="Independent observations under the same conditions.",
                         limitations="No independent replication.", rationale="A transient drift would also fit.",
                         evidence_refs=[self.source])

    def next_lead(self):
        self.lead = self.s.next_actor("run")
        self.s.roots.delivery.attribution.start(self.lead.thread, self.lead.turn)

    def call(self, tool, args, key):
        return self.s.call(self.lead, tool, args, key)

    def submit(self, key, args, *, rejected=None):
        request = dict(threadId=self.lead.thread, turnId=self.lead.turn, callId=key,
                       tool="gx_stage_claim", arguments=args)
        result = self.s.roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
        body = json.loads(result["contentItems"][0]["text"])
        self.assertEqual(result["success"], rejected is None, body)
        if rejected:
            row = self.db.execute("SELECT diagnostic_json FROM p0_response_tools WHERE call_id=?", (key,)).fetchone()
            self.diagnostic = json.loads(row[0])
            self.assertEqual((body["reason"], body["field"]), rejected)
            self.assertEqual((self.diagnostic["reason"], self.diagnostic["field"]), rejected)
            self.assertNotIn("claim_ref", body)
            self.assertNotIn("details", body)
        return body

    def transform(self, inputs=None):
        return self.call("gx_python_transform",
                         dict(inputs=inputs or [self.source], code=DIFFERENCES, output_filename="delta.json"), "delta")


class ClaimRecovery(ClaimStudy):
    def measure(self, selection, *extra):
        br = dict(branch(selection), hypothesis="Mean exceeds the reference.", alternative="Mean is at or below it.",
                  method_family="Series", discriminating_observation="Mean of the specified readings.",
                  budget_limits=dict(job_submissions=1, cpu_seconds=60))
        node = dict(op="add_node", branch="local:" + selection, node="local:sample", capability=fixture.METHOD,
                    inputs=[self.source], parameters={"selection": selection}, depends_on=[],
                    question="Check sensitivity to sample selection.")
        result = self.call("gx_decide_revision", {"decision": dict(
            mode="amend", evidence_refs=[self.source, *extra], ops=[br, node],
            rationale="Test the prespecified sample selection.")},
                           "measure-" + selection)
        job = self.s.settle(result["aliases"]["local:sample"])
        self.s.advance()
        self.next_lead()
        outputs = manifest.read_manifest(self.db, job["job_id"])["completion"]["outputs"]
        return next(o["artifact_ref"] for o in outputs if o["output_name"] == "mean.json")

    def test_author_can_correct_shape_without_leaking_prose_or_lowering_a_level(self):
        payload = dict(self.base, evidence_refs=self.source, private_key="private_value")
        del payload["scope"]
        info = self.submit("shape", payload, rejected=("claim_fields", "scope"))
        self.assertEqual((info["missing_fields"], info["unexpected_field_count"]), (["scope"], 1))
        self.assertNotIn("private", json.dumps([info, self.diagnostic]))
        info = self.submit("type", dict(self.base, evidence_refs=self.source), rejected=("claim_type", "evidence_refs"))
        self.assertEqual((info["expected_type"], info["actual_type"]), ("array", "string"))
        info = self.submit("direction", dict(self.base, level="limited_support"), rejected=("claim_ground", "level"))
        for token in ("admissible_levels", self.source, self.base["scope"], "insufficient"):
            self.assertNotIn(token, json.dumps([info, self.diagnostic]))
        self.submit("scope", dict(self.base, scope="{{material_scope}}"), rejected=("claim_scope", "scope"))
        self.submit("previous", dict(self.base, previous_claim_ref="unknown"),
                    rejected=("claim_previous", "previous_claim_ref"))
        self.assertEqual(self.s.rows("SELECT subject_id FROM events WHERE kind='v6.claim.staged'"), [])
        self.assertEqual(self.submit("fixed", self.base)["status"], "PROPOSED")

    def test_private_and_missing_indistinguishable_no_refresh_job(self):
        tr = self.transform()
        ref = tr["artifact_ref"]
        key = self.s.roots._binding(self.lead.thread)["root_key"]
        reason = ("claim_references", "evidence_refs")
        payload = dict(self.base, evidence_refs=[self.source, ref, "unknown"])
        info = self.submit("mixed", payload, rejected=reason)
        self.assertEqual([r["status"] for r in info["references"]], ["presented", "own_unfrozen", "unavailable"])
        self.assertNotIn(ref, json.dumps([info, self.diagnostic]))
        self.db.execute("DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?", (key, ref))
        real = self.submit("inaccessible", dict(self.base, evidence_refs=[ref]), rejected=reason)
        original = self.diagnostic
        fake = self.submit("missing", dict(self.base, evidence_refs=["unknown"]), rejected=reason)
        self.assertEqual(real, fake)
        self.assertNotEqual(original.pop("request_sha"), self.diagnostic.pop("request_sha"))
        self.assertEqual(original, self.diagnostic)
        self.assertEqual(v6_claims.current(self.db, self.run_id), [])
        self.assertEqual(self.s.rows("SELECT job_id FROM jobs"), [])

    def test_inconclusive_is_preserved_with_the_actual_computation(self):
        tr = self.transform()
        ref = tr["artifact_ref"]
        body = dict(self.base, statement="The differences are 2 and 2. Persistence is unresolved.", evidence_refs=[ref])
        info = self.submit("pending", body, rejected=("claim_references", "evidence_refs"))
        self.assertEqual(info["references"], [{"index": 0, "status": "own_unfrozen"}])
        self.measure("all")
        deltas = self.s.read_json_artifact(self.lead, ref, "review")["deltas"]
        self.assertEqual(deltas, [self.raw[1]-self.raw[0], self.raw[2]-self.raw[1]])
        staged = self.submit("retain", body)["claim_ref"]
        self.assertIsNone(v6_claims.read_revision(self.db, self.run_id, staged))
        self.call("gx_decide_revision", {"decision": draft(evidence=[ref, staged])}, "adopt")
        active = v6_claims.read_revision(self.db, self.run_id, staged)
        self.assertEqual(active["publication"]["level"], "insufficient")
        self.assertEqual(active["source_records"][0]["sha256"], tr["sha256"])
        self.assertEqual(active["qualitative_notes"]["statement"], body["statement"])
        self.assertEqual(active["qualitative_notes"]["status"], "UNVERIFIED")
        self.assertEqual(active["verified_metrics"], [])

    def check_support(self, attach, *, immediate=False):
        prediction = dict(target="analysis", data_refs=[self.source], observable="/metrics/reading", operator="gt",
                          threshold=2, method=dict(capability=fixture.METHOD, output="mean.json", metric_id="reading",
                                                   input_role="readings", parameters={"selection": "all"}, unit="1"))
        claim = dict(self.base, level="open", statement="The mean will exceed the reference.",
                     criteria="Compare the mean with the declared threshold.", prediction=prediction)
        registered = self.submit("register", claim)["claim_ref"]
        mean = self.measure("all", registered)
        self.assertEqual(self.s.read_json_artifact(self.lead, mean, "read-mean")["value"], 3)
        parent = self.s.brief(self.lead)["claims"][0]["claim_revision_id"]
        claim.update(level="limited_support", previous_claim_ref=parent, evidence_refs=[mean],
                     rationale="Mean {{metric:reading}}. Consider sensitivity separately.")
        if attach:
            tr = self.transform()
            claim["evidence_refs"].append(tr["artifact_ref"])
            pending = self.submit("own", claim, rejected=("claim_references", "evidence_refs"))
            self.assertEqual(pending["references"][1], {"index": 1, "status": "own_unfrozen"})
        if immediate:
            self.s.read_json_artifact(self.lead, tr["artifact_ref"], "review")
        else:
            self.measure("tail")
        head = self.s.brief(self.lead)["claims"][0]
        if parent != head["claim_revision_id"]:
            self.submit("stale", claim, rejected=("claim_previous", "previous_claim_ref"))
        self.assertEqual(head["maturity"]["direction"], "supported")
        claim["previous_claim_ref"] = head["claim_revision_id"]
        bad = self.submit("bad", dict(claim, rationale="Mean {{metric:missing}}."),
                          rejected=("claim_metric", "rationale"))
        self.assertIn("reading", bad["available_metrics"])
        info = self.submit("literal", dict(claim, statement="The mean was 3.00."),
                           rejected=("claim_number", "statement"))
        self.assertIn("reading", info["available_metrics"])
        ref = self.submit("correct", claim)["claim_ref"]
        refs = [*claim["evidence_refs"], ref]
        result = self.call("gx_decide_revision", {"decision": draft(evidence=refs)}, "adopt")
        published, = result["claim_revisions"]
        current = v6_claims.read_revision(self.db, self.run_id, ref)
        self.assertEqual(current["publication"]["supporting_refs"], [mean])
        self.assertEqual(current["evidence_refs"], claim["evidence_refs"])
        reading, = current["verified_metrics"]
        self.assertEqual((reading["artifact_ref"], reading["display"]), (mean, "3.00"))
        if attach:
            saved, = self.s.rows("SELECT transform_id,artifact_ref,artifact_sha256 FROM p0_derived_transforms")
            self.assertEqual((saved["transform_id"], saved["artifact_ref"], saved["artifact_sha256"]),
                             (tr["transform_id"], tr["artifact_ref"], tr["sha256"]))
            self.assertEqual(current["source_records"][1]["sha256"], tr["sha256"])
        self.assertEqual(len(self.s.rows("SELECT job_id FROM jobs")), 1 if immediate else 2)
        cli = publication.ClaimPublication()
        cli.gx, cli.folder = self.s, self.work
        operator, = cli.cli("status")["claims"]
        out = self.work / "export"
        capture(self.s.state / "gx.db", self.run_id, out)
        exported = Capture(out).claim(current["hypothesis_id"])
        cli.observe("schedule", {"schedule": "independent review"}, data=[])
        self.next_lead()
        received = self.s.brief(self.lead)["claims"][0]
        for view in (published, operator, exported, received):
            self.assertEqual(view["publication"]["level"], "limited_support")
            self.assertEqual(view["publication"]["supporting_refs"], [mean])

    def test_registered_result_with_same_transform_and_no_downgrade(self):
        self.check_support(True)

    def test_registered_result_with_same_turn_analysis(self):
        self.check_support(True, immediate=True)

    def test_registered_result_without_supplement(self):
        self.check_support(False)

    def test_retracted_input_invalidates_a_new_citation_and_a_pending_adoption(self):
        from gx_core.artifacts import ArtifactService
        assets = ArtifactService(self.db)
        raw = assets.read_bytes(self.source)
        with store.transaction(self.db):
            v62_sources.persist_index(self.db, self.run_id, self.source, assets.describe(self.source)["sha256"],
                "series.json", "text", len(raw), {}, v62_sources.document_index(raw, "text"))
        first = self.call("gx_python_transform", dict(inputs=[self.source], output_filename="copy.json",
            code="from pathlib import Path\nPath(OUTPUT_PATH).write_bytes(Path(INPUTS[0]['path']).read_bytes())"), "copy")
        ref = self.transform([first["artifact_ref"]])["artifact_ref"]
        self.measure("all")
        body = dict(self.base, evidence_refs=[ref])
        proposal = self.submit("eligible", body)["claim_ref"]
        with store.transaction(self.db, transaction_owner="test", operation="retract", run_id=self.run_id):
            source_id, = self.db.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (self.source,)).fetchone()
            store.transition(self.db, machine="source", subject_id=source_id, to_state="RETRACTED", actor="observer")
        self.submit("removed", body, rejected=("claim_origin", "evidence_refs"))
        with self.assertRaises(ScopeDenied):
            self.call("gx_decide_revision", {"decision": draft(evidence=[ref, proposal])}, "withdrawn")
        self.assertIsNone(v6_claims.read_revision(self.db, self.run_id, proposal))

    def test_withdrawal_cannot_block_a_correction_based_on_new_evidence(self):
        from gx_core.artifacts import ArtifactService
        assets = ArtifactService(self.db)
        raw = assets.read_bytes(self.source)
        with store.transaction(self.db):
            v62_sources.persist_index(self.db, self.run_id, self.source, assets.describe(self.source)["sha256"],
                "series.json", "text", len(raw), {}, v62_sources.document_index(raw, "text"))
        ref = self.transform()["artifact_ref"]
        self.measure("all")
        old = self.submit("first", dict(self.base, evidence_refs=[ref]))["claim_ref"]
        self.call("gx_decide_revision", {"decision": draft(evidence=[ref, old])}, "adopt")
        original = v6_claims.read_revision(self.db, self.run_id, old)
        cli = publication.ClaimPublication()
        cli.gx, cli.folder = self.s, self.work
        independent = cli.observe("new", {"survey": "new instrument, awaiting replication"}, data=[])
        self.next_lead()
        head = self.s.brief(self.lead)["claims"][0]["claim_revision_id"]
        with store.transaction(self.db, transaction_owner="test", operation="retract", run_id=self.run_id):
            source_id, = self.db.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (self.source,)).fetchone()
            store.transition(self.db, machine="source", subject_id=source_id, to_state="RETRACTED", actor="observer")
        change = dict(self.base, previous_claim_ref=head, rationale="The replacement survey alone cannot settle this.")
        self.submit("reuse", dict(change, evidence_refs=[ref, independent]), rejected=("claim_origin", "evidence_refs"))
        updated = self.submit("revise", dict(change, evidence_refs=[independent]))["claim_ref"]
        self.call("gx_decide_revision", {"decision": draft(evidence=[updated, independent])}, "update")
        published = v6_claims.read_revision(self.db, self.run_id, updated)
        self.assertEqual(published["hypothesis_id"], original["hypothesis_id"])
        self.assertEqual(published["evidence_refs"], [independent])
        self.assertIn(ref, published["inherited_evidence_refs"])
        self.assertNotIn(ref, published["publication"]["supporting_refs"])
        self.assertEqual(v6_claims.read_revision(self.db, self.run_id, old), original)


class OpeningAnalysis(ClaimStudy):
    opening_observation = True

    def test_same_turn_analysis_can_close_with_its_observation(self):
        def snapshot():
            return self.db.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?",
                                   (self.lead.task_id,)).fetchone()[0]
        frozen = snapshot()
        table = self.transform()
        ref = table["artifact_ref"]
        body = dict(self.base, evidence_refs=[self.source, ref])
        self.s.roots._call(dict(threadId=self.lead.thread, turnId=self.lead.turn, callId="unconfirmed",
                                tool="gx_read_artifact", arguments={"ref": ref}))
        pending = self.submit("pending", body, rejected=("claim_references", "evidence_refs"))
        self.assertEqual(pending["references"][1]["status"], "own_unfrozen")
        self.assertEqual(self.s.read_json_artifact(self.lead, ref, "read-result")["deltas"], [2, 2])
        staged = self.submit("attach", body)["claim_ref"]
        self.assertIn("gx_read_artifact", pending["error"])
        close = self.call("gx_close_run", dict(conclusion=body["statement"], evidence_refs=[self.source, ref],
                          claim_refs=[staged], stop_reason="SCIENTIFIC_COMPLETION", unresolved=[]), "close")
        self.assertEqual(close["outcome"], "adopted")
        self.s.advance()
        self.assertEqual(self.db.execute("SELECT status FROM v6_goals WHERE run_id=?", (self.run_id,)).fetchone()[0], "CLOSED")
        claim = v6_claims.read_revision(self.db, self.run_id, staged)
        self.assertEqual(claim["publication"]["level"], "insufficient")
        self.assertEqual(claim["source_records"][1]["sha256"], table["sha256"])
        self.assertEqual(claim["verified_metrics"], [])
        self.assertNotIn(ref, claim.get("source_record_counts", {}))
        self.assertEqual(claim["source_records"][1]["record_nature"], "analysis")
        self.assertEqual(claim["publication"]["supporting_refs"], [])
        self.assertEqual(self.s.rows("SELECT job_id FROM jobs"), [])
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 1)
        self.assertEqual(frozen, snapshot())

    def test_same_turn_analysis_cannot_become_a_prediction_input_or_a_measurement(self):
        ref = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, ref, "review")
        body = dict(self.base, evidence_refs=[ref])
        staged = self.submit("direction", dict(body, level="limited_support"))
        self.assertEqual(staged["status"], "PROPOSED")
        self.assertEqual(staged.get("formal_grounding"), "ungrounded_exploratory")
        self.assertIn("evidence_note", staged)
        # Same-key idempotent replay returns identical exploratory receipt
        self.assertEqual(self.submit("direction", dict(body, level="limited_support")), staged)
        # Inert until adopted; still zero active adopted claims before decision
        self.assertEqual(v6_claims.current(self.db, self.run_id), [])
        prediction = dict(target="analysis", data_refs=[ref], observable="/metrics/reading", operator="gt",
                          threshold=2, measurement_schema="series/1")
        with self.assertRaisesRegex(ScopeDenied, "Prediction data"):
            self.call("gx_stage_claim", dict(body, level="open", prediction=prediction), "prediction")
        self.assertEqual(v6_claims.current(self.db, self.run_id), [])
        # Adopting the exploratory directional proposal publishes insufficient with zero supporting_refs
        self.call("gx_decide_revision", {"decision": draft(evidence=[ref, staged["claim_ref"]])}, "adopt-exploratory")
        active = v6_claims.read_revision(self.db, self.run_id, staged["claim_ref"])
        self.assertEqual(active["publication"]["level"], "insufficient")
        self.assertEqual(active["publication"]["proposed_level"], "limited_support")
        self.assertEqual(active["publication"]["supporting_refs"], [])
        self.assertEqual(self.s.rows("SELECT job_id FROM jobs"), [])
