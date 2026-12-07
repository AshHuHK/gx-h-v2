"""A decision reference retains its task's goal version after an operator revises the goal."""
import unittest
from contextlib import closing

from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_decisions
from gx_core.persistence import store
from gx_core.web import research
from tests import test_v6_operator_recovery as operator


class HistoricalDecisionReference(unittest.TestCase):
    def test_old_decision_remains_queryable_after_confirmed_revision(self):
        study = operator.OperatorRecovery()
        self.addCleanup(study.doCleanups)
        study.setUp()
        with closing(store.open_store(study.db_path)) as db:
            project, = db.execute("SELECT project_ref FROM runs WHERE run_id=?", (study.run_id,)).fetchone()
            receipt = v6_decisions.adopt(db, **study.claim(db),
                                         decision=operator.decision(operator.branch("local:counts")))
        self.assertEqual(receipt["outcome"], "adopted")
        ref = {"decision_ref": [receipt["decision_ref"]]}

        def basis(**query):
            return research.basis(study.state, project, study.run_id, query)

        original = basis(**ref)
        item, = original["lead_decisions"]
        revised_goal = "Which uncertainties should be measured in the next dataset?"
        preview = study.action("revise", {"kind": "change", "items": [
            {"item_type": "objective", "item_id": "objective", "expected_version": 1, "value": revised_goal}
        ]})["result"]
        confirm = {"kind": "confirm", "change_id": preview["change_id"], "preview_sha256": preview["preview_sha256"]}
        if preview.get("required_confirmation"):
            confirm.update(acknowledge_consequences=preview["required_confirmation"]["acknowledge_consequences"])
        self.assertEqual(study.action("confirm", confirm)["result"]["status"], "committed")
        self.assertEqual((basis()["goal_version"], basis()["goal"]), (2, revised_goal))

        for query in (ref, {**ref, "before_event": [str(item["event_id"])]}, {**ref, "goal_version": ["1"]}):
            with self.subTest(query=query):
                history = basis(**query)
                self.assertEqual((history["goal_version"], history["goal"]), (1, original["goal"]))
                self.assertEqual(history["lead_decisions"], [item])
        for bounds in ({"goal_version": ["2"]}, {"before_event": [str(item["event_id"] - 1)]}):
            with self.subTest(bounds=bounds), self.assertRaisesRegex(SchemaInvalid, "not published"):
                basis(**ref, **bounds)


if __name__ == "__main__":
    unittest.main()
