"""The archived observation and the current relation have separate audit histories."""
import unittest

from acceptance.v62a.interleavings_fixture import Scenario
from gx_core.p0 import evidence_audit_closeout as audit, v6_native
from tests import test_phase17_observation_late as late
from tests.scripted_read_transport import ConfirmedReads


class ClosingLead(ConfirmedReads, Scenario):
    """Use the study's existing native connection and acknowledge endpoint delivery."""
    def __init__(self, case):
        super().__init__(case.tmp, reopen=True)
        self.conn, self.roots, self.run_id = case.db, case.roots, case.run


class ObservationAudit(unittest.TestCase):
    def setUp(self):
        self.study = late.LateReference()
        self.addCleanup(self.study.doCleanups)
        self.study.setUp()

    def test_reevaluation_keeps_original_digest_and_reads_the_requested_cursor(self):
        study = self.study
        case = study.case

        def evaluate(cursor):
            writes = case.db.total_changes
            result = audit.reevaluate_snapshot(case.db, case.run, claimed_result={}, through_event=cursor)
            self.assertEqual(case.db.total_changes, writes)
            self.assertIsNone(result["archived"])
            return result["current"]

        original = evaluate(study.before)
        then, = original["observation_equivalences"]
        study.assert_relation(then, "C", "B", "confirmed")
        after = study.release()
        current = evaluate(after)
        now, = current["observation_equivalences"]
        study.assert_relation(now, "C", "B", "baseline_refuted", "observation_scope_conflict")
        self.assertTrue(original["evidence_table_digest"])
        self.assertEqual(evaluate(study.before), original)
        self.assertEqual(study.published(), study.original)
        self.assertEqual(study.cursor(), after)

    def test_close_receipt_retains_the_refuted_relation_across_replay(self):
        study = self.study
        study.release()
        case = study.case
        world = ClosingLead(case)
        lead = world.next_actor("run")
        refs = [case.state(name)["result_ref"] for name in ("B", "C")]
        citations = []
        for ref in refs:
            page = world.call(lead, "gx_read_artifact", {"ref": ref, "endpoint_offset": 0}, "read-" + ref)
            endpoint, = page["endpoint_rows"]
            citations.append(endpoint["cite"])
        args = dict(conclusion="The two estimates have equal means but use different observation windows.",
                    evidence_refs=refs, metric_refs=citations)
        receipt = world.call(lead, v6_native.CLOSE, args, "close")
        world.advance()
        self.assertEqual(world.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])
        row, = receipt["observation_equivalences"]
        study.assert_relation(row, "C", "B", "baseline_refuted", "observation_scope_conflict")
        self.assertEqual(world.call(lead, v6_native.CLOSE, args, "close"), receipt)
        self.assertEqual(study.published(), study.original)
