"""At one event cursor the table, the Lead, the PI and the report state the same formal rows; later events leave them as they were."""
import json
import re
import unittest
from pathlib import Path

from gx_core.p0 import consumption_gate, manifest, research_report, v6_goal, v62_sources
from gx_core.web import research
from tests import test_handoff_and_inflight_claims as cpu
from tests import test_property_coordinate_instances as instances
from tests.test_endpoints_enzyme_and_sources import withdraw


def stated(row):
    """What every reader says about one claim."""
    return (row["claim_binding_id"], row["measured_state"], row["status"], row["affects_promotion"],
            json.dumps(row["bound_evaluations"], sort_keys=True))


def reported(view):
    """The statuses the report's own rows state for each claim they name."""
    said = {}
    for claim in {row[0] for row in view["table"]}:
        for line in view["report"]:
            if claim in line:
                said.setdefault(claim, set()).update(re.findall(r"\*\*(\w+)\*\*", line))
    return said


def outputs(db, job):
    return manifest.read_manifest(db, job["job_id"])["completion"]["outputs"]


def review(db, job):
    """The document in which the reviewing job stated its reading."""
    return next(o["artifact_ref"] for o in outputs(db, job) if o["output_name"].endswith(".json"))


class ReaderCursors(unittest.TestCase):
    def study(self):
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        tmp, db, rid, src, _, _, generator, reviewer, _ = case._run_pipeline()
        closed = instances.read_back(case, tmp, db, rid, src)
        run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        packet = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                                       "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])
        claims = {row["claim_binding_id"] for row in closed["formal"]}

        def at(cursor):
            files = research_report.export(db, rid, tmp / f"at-{cursor}", {}, as_of_seq=cursor)
            table = json.loads(Path(files["result"]).read_bytes())
            lead = v6_goal._brief(db, run, goal, packet["head"], [], cursor, None)
            pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(cursor)]})
            return dict(
                table=sorted(stated(r) for r in table["evidence_table"]["rows"] if r.get("claim_binding_id") in claims),
                lead=sorted(stated(r) for job in lead["scientific_settlements"]
                            for r in job.get("required_claim_assessments", []) if r.get("claim_binding_id") in claims),
                pi=sorted(stated(r) for r in pi["evidence_table"]["rows"] if r.get("claim_binding_id") in claims),
                report=[line for line in Path(files["report"]).read_text().splitlines() if any(c in line for c in claims)],
                everything=table["evidence_table"])
        return db, rid, closed, at, generator, reviewer

    def agree(self, view):
        self.assertTrue(view["table"])
        self.assertEqual(view["lead"], view["table"])
        self.assertEqual(view["pi"], view["table"])
        for claim, _, status, _, _ in view["table"]:
            self.assertTrue(any(claim in line and status in line for line in view["report"]), (claim, status, view["report"]))
        tabled = {}
        for claim, _, status, _, _ in view["table"]:
            tabled.setdefault(claim, set()).add(status)
        self.assertEqual(reported(view), tabled)

    def test_readers_agree_at_the_closing_cursor_and_later_events_leave_it_unchanged(self):
        db, rid, closed, at, generator, reviewer = self.study()
        sealed = at(closed["cursor"])
        self.agree(sealed)
        self.assertEqual(sealed["table"], sorted(map(stated, closed["formal"])))
        # Later events: the review that settled the claim and the forwarded structure are both withdrawn.
        forwarded = next(o for o in outputs(db, generator) if o["output_name"].endswith(".cif"))
        withdraw(db, rid, review(db, reviewer), "json")
        withdraw(db, rid, forwarded["artifact_ref"], "text")
        self.assertGreater(v62_sources.head_seq(db), closed["cursor"])
        self.assertEqual(at(closed["cursor"]), sealed)

    def test_a_receipt_recorded_later_for_the_same_job_leaves_the_earlier_cursor_unchanged(self):
        db, rid, closed, at, generator, _ = self.study()
        sealed = at(closed["cursor"])
        forwarded = next(o for o in outputs(db, generator) if o["output_name"].endswith(".cif"))
        later, _ = instances.record(db, rid, forwarded, member="AG", criteria=instances.CRITERIA,
                                    status="INELIGIBLE_REJECTED")
        self.assertEqual(at(closed["cursor"]), sealed)

        def receipt(cursor):
            """The receipt a reader at this cursor is given for the job."""
            from gx_core.jobs import verification as _verif
            relation, args = _verif.receipts_at(db, cursor)
            return db.execute(f"SELECT receipt_sha256 FROM {relation} WHERE job_id=?",
                              (*args, generator["job_id"])).fetchone()[0]

        # From the event that recorded it, the later receipt is the one every reader is given.
        self.assertEqual(receipt(later - 1), receipt(closed["cursor"]))
        self.assertNotEqual(receipt(later), receipt(closed["cursor"]))
        self.assertEqual(receipt(None), receipt(later))

    def test_readers_agree_again_after_the_settling_review_is_withdrawn(self):
        db, rid, closed, at, _, reviewer = self.study()
        sealed = at(closed["cursor"])
        withdraw(db, rid, review(db, reviewer), "json")
        now = at(v62_sources.head_seq(db))
        self.agree(now)
        # The withdrawal changed what the table states about the claim, and the text of the report changed with it.
        self.assertNotEqual(now["table"], sealed["table"])
        self.assertNotEqual(reported(now), reported(sealed))
        self.assertEqual(at(closed["cursor"]), sealed)


if __name__ == "__main__":
    unittest.main()
