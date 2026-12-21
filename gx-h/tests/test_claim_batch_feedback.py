"""Exercise real claim callbacks and draft storage with scripted transport."""
import json
import unittest

from gx_core.p0 import v6_claims
from tests.test_science_claim_recovery import ClaimStudy


class ClaimBatchFeedback(ClaimStudy):
    def payload(self, **updates):
        draft = dict(self.base, level="limited_support", statement="PrivateMean was 73.21.",
                     criteria="PrivateCutoff was 92.53.")
        draft.update(updates)
        return draft

    def assert_inert(self, info):
        safe = json.dumps([info, self.diagnostic])
        for value in ("PrivateMean", "73.21", "PrivateCutoff", "92.53", "PrivateScope", "11.34",
                      self.source, self.base["scope"], "admissible_levels", "insufficient", "limited_support"):
            self.assertNotIn(value, safe)
        self.assertEqual(self.s.rows("SELECT subject_id FROM events WHERE kind='v6.claim.staged'"), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM artifacts WHERE kind=?",
                                         (v6_claims.DRAFT_KIND,)).fetchone()[0], 0)

    def test_independent_issues_return_in_order_and_author_can_revise(self):
        original = self.payload()
        info = self.submit("multi", original, rejected=("claim_number", "statement"))
        self.assertEqual(original, self.payload())
        self.assertIn("No declared metric", info["error"])
        self.assertNotIn("{{metric:", info["error"])
        self.assert_inert(info)
        with self.subTest("independent issues"):
            self.assertEqual(info.get("issues"), [
                dict(field="statement", reason="claim_number"),
                dict(field="criteria", reason="claim_number"),
                dict(field="level", reason="claim_ground"),
            ])
        self.assert_inert(self.submit("still-unqualified", dict(self.base, level=original["level"]),
                                      rejected=("claim_ground", "level")))
        self.assertEqual(self.submit("author-revision", self.base)["status"], "PROPOSED")

    def test_exploratory_context_can_retain_values_without_declaring_a_metric(self):
        ref = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, ref, "inspect")
        body = dict(self.base, level="open", rationale="Both successive differences were 2.",
                    limitations="Only 3 measurements.", evidence_refs=[self.source, ref])
        self.assertEqual(self.submit("notes", body)["status"], "PROPOSED")

    def test_missing_authority_suppresses_content_diagnostics(self):
        info = self.submit("missing", self.payload(evidence_refs=[self.source, "private-missing"]),
                           rejected=("claim_references", "evidence_refs"))
        self.assert_inert(info)
        for token in ("private-missing", "claim_number", "claim_ground", "issues"):
            self.assertNotIn(token, json.dumps([info, self.diagnostic]))

    def test_unresolved_scope_precludes_judging_direction(self):
        info = self.submit("scope-unresolved", self.payload(scope="PrivateScope with {{metric:missing}}."),
                           rejected=("claim_number", "statement"))
        self.assert_inert(info)
        self.assertNotIn("claim_ground", json.dumps([info, self.diagnostic]))
        with self.subTest("scope metric error"):
            self.assertIn(dict(field="scope", reason="claim_metric"), info.get("issues", []))
        with self.subTest("numeric domain scope passes while statement and criteria still reject in order"):
            num_scope = self.submit("scope-numeric-ok", self.payload(scope="PrivateScope above 11.34."),
                                    rejected=("claim_number", "statement"))
            self.assert_inert(num_scope)
            self.assertEqual(num_scope.get("issues"), [
                dict(field="statement", reason="claim_number"),
                dict(field="criteria", reason="claim_number"),
                dict(field="level", reason="claim_ground"),
            ])


if __name__ == "__main__":
    unittest.main()
