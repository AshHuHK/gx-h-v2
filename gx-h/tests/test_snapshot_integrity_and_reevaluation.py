"""Whether an archived result was altered is read from digests. What the present evaluator concludes is asked apart."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.domain import ids
from gx_core.p0 import evidence_audit_closeout, research_report, scientific_units, v62_outputs
from tests.test_recorded_reading_assessments import settled_study


def archived_result(db, run):
    """The result the report export writes for a closed run."""
    with tempfile.TemporaryDirectory() as tmp:
        exported = research_report.export(db, run, Path(tmp), {"test": True})
        return json.loads(Path(exported["result"]).read_text(encoding="utf-8"))


def hashed_again(result):
    """Take the digest of the archived table again, as someone who altered it with care would."""
    table = result["evidence_table"]
    table["evidence_table_digest"] = ids.sha256_of_obj(
        {key: value for key, value in table.items() if key != "evidence_table_digest"})
    result["evidence_table_digest"] = table["evidence_table_digest"]


class ArchivedResult(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.study, cls.case, cls.db, cls.rid, _ = settled_study()
        cls.addClassCleanup(cls.study.doCleanups)
        cls.result = archived_result(cls.db, cls.rid)
        cls.closed = cls.result["closure"]["closed_event"]

    def verify(self, result=None):
        return evidence_audit_closeout.verify_gate11_snapshot_integrity(
            self.db, self.rid, claimed_result=self.result if result is None else result, through_event=self.closed)

    def reevaluate(self, **named):
        return evidence_audit_closeout.reevaluate_snapshot(
            self.db, self.rid, claimed_result=self.result, through_event=self.closed, **named)

    def test_intact_archive_is_verified_from_digests_and_nothing_is_evaluated_again(self):
        written = self.db.total_changes
        with patch.object(evidence_audit_closeout, "build_evidence_table", side_effect=AssertionError("rebuilt")), \
                patch.object(scientific_units, "assess_reading", side_effect=AssertionError("compared again")):
            verdict = self.verify()
        self.assertEqual((verdict["integrity_ok"], verdict["tamper_detected"], verdict["mismatches"]),
                         (True, False, []))
        self.assertEqual(verdict["checked"], {"evidence_table": True, "closing_decision_digest": True,
                                              "sealed_records": 1})
        self.assertEqual(self.db.total_changes, written)

    def test_each_alteration_of_the_archive_shows_in_a_digest(self):
        def row(result):
            result["evidence_table"]["rows"][0]["status"] = "CONTRADICTED"

        def row_hashed_again(result):
            row(result)
            hashed_again(result)

        def earlier_cursor_hashed_again(result):
            result["evidence_table"]["through_event"] = self.closed - 1
            hashed_again(result)

        self.assertEqual((self.result["promotable_candidates"], self.result["promotable_candidates_scope_required"]),
                         (["AS"], False))
        for name, alter, fields in (
            ("headline candidates", lambda r: r.update(promotable_candidates=["AG", "AS"]),
             ["promotable_candidates"]),
            ("headline digest", lambda r: r.update(evidence_table_digest="0" * 64), ["evidence_table_digest"]),
            ("headline scope", lambda r: r.update(promotable_candidates_scope_required=True),
             ["promotable_candidates_scope_required"]),
            ("headline adjudications",
             lambda r: r["molecule_adjudications"][0].update(molecule_verdict="PROMOTABLE"),
             ["molecule_adjudications"]),
            ("a row of the table", row, ["evidence_table", "closing_decision_digest"]),
            # A table altered and hashed again is consistent in itself. It is not the table the run was closed on.
            ("a row, with the table hashed again", row_hashed_again, ["closing_decision_digest"]),
            ("another cursor, with the table hashed again", earlier_cursor_hashed_again, ["through_event"]),
            ("the table removed", lambda r: r.pop("evidence_table"),
             ["evidence_table_digest", "promotable_candidates", "molecule_adjudications", "closing_decision_digest"]),
        ):
            with self.subTest(name):
                result = copy.deepcopy(self.result)
                alter(result)
                verdict = self.verify(result)
                self.assertEqual([m["field"] for m in verdict["mismatches"]], fields)
                self.assertEqual((verdict["integrity_ok"], verdict["tamper_detected"]), (False, True))

    def test_present_evaluator_concluding_the_same_shows_no_difference(self):
        written = self.db.total_changes
        again = self.reevaluate()
        self.assertEqual((again["differences"], again["same_conclusion"]), ([], True))
        self.assertEqual(again["archived"]["promotable_candidates"], ["AS"])
        self.assertEqual(again["archived"]["molecule_verdicts"],
                         [["head_tail:AG", "UNMET"], ["head_tail:AS", "PROMOTABLE"]])
        # Each side states the versions it was produced under. The archive names no assessor of its own.
        self.assertEqual(again["archived"]["versions"], {"evidence_table": "gx.evidence_table/1"})
        self.assertEqual(again["current"]["versions"], {"evidence_table": "gx.evidence_table/1",
                                                       "reading_assessor": v62_outputs.ASSESSOR})
        self.assertEqual(again["recorded_readings"], {"assessed": 6, "differences": []})
        self.assertEqual(self.db.total_changes, written)

    def test_named_reading_version_is_stated_by_the_side_that_was_read_under_it(self):
        for named, field in (({"gate_reading": 2}, "confidence_gate_reading"),
                             ({"scale_reading": 1}, "metric_scale_reading")):
            with self.subTest(field):
                again = self.reevaluate(**named)
                self.assertEqual(again["current"]["versions"][field], next(iter(named.values())))
                self.assertNotIn(field, again["archived"]["versions"])
                # This study recorded its gates and scales, so a named version changes no verdict.
                self.assertEqual(([d["field"] for d in again["differences"]], again["same_conclusion"]),
                                 (["evidence_table_digest"], True))

    def test_archive_without_a_table_states_no_conclusion_to_compare(self):
        result = {key: value for key, value in self.result.items()
                  if key not in ("evidence_table", "evidence_table_digest", "promotable_candidates",
                                 "promotable_candidates_scope_required", "molecule_adjudications")}
        again = evidence_audit_closeout.reevaluate_snapshot(self.db, self.rid, claimed_result=result,
                                                            through_event=self.closed)
        self.assertEqual((again["archived"], again["differences"], again["same_conclusion"]), (None, [], None))
        self.assertEqual(again["current"]["promotable_candidates"], ["AS"])
        self.assertEqual(again["recorded_readings"], {"assessed": 6, "differences": []})
        # The closing decision recorded the digest of a table, and this archive has none to show for it.
        self.assertEqual([m["field"] for m in self.verify(result)["mismatches"]], ["closing_decision_digest"])

    def test_closing_decision_whose_receipt_is_not_found_leaves_its_digest_unchecked_and_says_so(self):
        # The ledger cannot be brought into this state: a close is found through its decision's receipt, and a
        # decision can be neither updated nor deleted. The close is therefore given here by a stand-in.
        close = research_report.completed_close(self.db, self.rid, as_of_seq=self.closed)
        with patch.object(research_report, "completed_close", return_value={**close, "decision_ref": "no decision"}):
            verdict = self.verify()
        self.assertEqual((verdict["integrity_ok"], verdict["mismatches"]), (True, []))
        self.assertEqual(verdict["checked"], {"evidence_table": True, "closing_decision_digest": False,
                                              "sealed_records": 1})

    def test_record_of_a_job_that_had_not_settled_at_the_cursor_is_not_read(self):
        settled = self.db.execute(
            "SELECT MIN(event_id) FROM events WHERE run_id=? AND subject_id=? AND kind='job.transition'"
            " AND new_state='SUCCEEDED'", (self.rid, self.case["job_id"])).fetchone()[0]
        for cursor, records, readings in ((settled - 1, 0, 0), (settled, 1, 6)):
            with self.subTest(cursor=cursor - settled):
                verdict = evidence_audit_closeout.verify_gate11_snapshot_integrity(
                    self.db, self.rid, claimed_result={}, through_event=cursor)
                again = evidence_audit_closeout.reevaluate_snapshot(
                    self.db, self.rid, claimed_result={}, through_event=cursor)
                self.assertEqual((verdict["checked"]["sealed_records"], verdict["mismatches"]), (records, []))
                self.assertEqual(again["recorded_readings"], {"assessed": readings, "differences": []})

    def test_assessor_that_answers_otherwise_is_listed_beside_the_record_and_is_not_tampering(self):
        with patch.object(scientific_units, "assess_reading", return_value="UNMET"), \
                patch.object(evidence_audit_closeout, "ASSESSOR", "gx.reading_assessment/next"):
            again, verdict = self.reevaluate(), self.verify()
        changed = again["recorded_readings"]["differences"]
        self.assertEqual(again["recorded_readings"]["assessed"], 6)
        pose = ("pose_preservation", v62_outputs.POSE_METRIC)
        self.assertEqual(sorted((c["job_id"], c["output_name"], c["frozen_clause"], c["metric_id"]) for c in changed),
                         sorted((self.case["job_id"], "cohort.json", clause, metric) for clause, metric in (
                             ("confidence_gates/0", "iptm"), ("confidence_gates/1", "pae"), pose, pose)))
        for change in changed:
            self.assertEqual((change["recorded"], change["current"]),
                             ({"status": "MET", "assessor": v62_outputs.ASSESSOR},
                              {"status": "UNMET", "assessor": "gx.reading_assessment/next"}))
        # The recorded verdicts stand in the table, so its conclusion is still the archived one.
        self.assertEqual((again["differences"], again["same_conclusion"]), ([], True))
        self.assertTrue(verdict["integrity_ok"])

    def test_present_evaluator_concluding_otherwise_is_a_difference_and_not_tampering(self):
        build = evidence_audit_closeout.build_evidence_table

        def another_evaluator(*args, **kwargs):
            table = build(*args, **kwargs)
            table["summary_facts"] = dict(table["summary_facts"], promotable_candidates=[])
            table["molecule_adjudications"] = [dict(m, molecule_verdict="UNMET")
                                               for m in table["molecule_adjudications"]]
            return table

        with patch.object(evidence_audit_closeout, "build_evidence_table", another_evaluator):
            again, verdict = self.reevaluate(), self.verify()
        self.assertEqual(again["differences"], [
            {"field": "promotable_candidates", "archived": ["AS"], "current": []},
            {"field": "molecule_verdicts", "archived": [["head_tail:AG", "UNMET"], ["head_tail:AS", "PROMOTABLE"]],
             "current": [["head_tail:AG", "UNMET"], ["head_tail:AS", "UNMET"]]}])
        self.assertFalse(again["same_conclusion"])
        self.assertEqual((verdict["integrity_ok"], verdict["tamper_detected"], verdict["mismatches"]),
                         (True, False, []))


class AlteredRecord(unittest.TestCase):
    def test_sealed_record_that_no_longer_hashes_to_its_digest_is_named(self):
        study, case, db, run, _ = settled_study(claims=False)
        self.addCleanup(study.doCleanups)
        result = archived_result(db, run)
        closed = result["closure"]["closed_event"]

        def verify():
            return evidence_audit_closeout.verify_gate11_snapshot_integrity(db, run, claimed_result=result,
                                                                            through_event=closed)

        self.assertTrue(verify()["integrity_ok"])
        completion = json.loads(db.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                                           (case["job_id"],)).fetchone()[0])
        for readings in completion["reading_assessments"]["outputs"].values():
            for rows in readings.values():
                for row in rows:
                    row["status"] = "MET"
        db.execute("UPDATE p0_execution_manifests SET completion_json=? WHERE job_id=?",
                   (json.dumps(completion), case["job_id"]))
        verdict = verify()
        self.assertEqual(verdict["mismatches"], [{"field": "sealed_record", "job_id": case["job_id"]}])
        self.assertTrue(verdict["tamper_detected"])
        # A record that cannot be verified is not assessed again either.
        again = evidence_audit_closeout.reevaluate_snapshot(db, run, claimed_result=result, through_event=closed)
        self.assertEqual(again["recorded_readings"], {"assessed": 0, "differences": []})


if __name__ == "__main__":
    unittest.main()
