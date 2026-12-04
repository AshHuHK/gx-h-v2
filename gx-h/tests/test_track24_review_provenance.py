import json
from pathlib import Path
import tempfile
import unittest

from gx_core.persistence import store
from gx_core.p0 import module_hierarchy, research_page, research_report, v6_jobs, v62_reports
from .test_wave2_brain_autonomy import _open_wave25_study


class ReviewProvenance(unittest.TestCase):
    def test_distinct_findings_on_one_original(self):
        study = _open_wave25_study(self)
        ref, other = study.materials[:2]
        def flag(actor, source, finding):
            store.append_event(study.conn, run_id=study.run_id,
                               kind=module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, actor=actor,
                               subject_kind="artifact", subject_id=f"flag-{actor}-{source}",
                               payload={"actor_thread_id":actor, "summary":finding, "source_refs":[source]})
        flag("unit-reader", ref, "Wrong units")
        flag("row-reader", ref, "Repeated row")
        items = v62_reports.substantive_counterevidence(study.conn, study.run_id)
        text = "\n".join(research_page._substantive_counterevidence_section(items, True))
        for part in ("2 名核验者、1 份原件", "Wrong units", "Repeated row", ref):
            self.assertIn(part, text)
        flag("row-reader", other, "Unmatched condition")
        items = v62_reports.substantive_counterevidence(study.conn, study.run_id)
        self.assertEqual(v62_reports.review_provenance_counts(items),
                         {"reviewer_count":2, "original_document_count":2, "independent_experiment_count":None})

    def test_missing_legacy_identity_does_not_claim_a_full_count(self):
        counts = v62_reports.review_provenance_counts([
            {"independent_sources":[{"actor_id":"reader"}], "source_refs":["table"]},
            {"independent_sources":[{"flag_ref":"legacy-flag"}], "source_refs":["table"]}])
        self.assertEqual(counts, {"reviewer_count":None, "original_document_count":1,
                                  "independent_experiment_count":None})

    def test_export_counts_two_host_reviewers_and_keeps_each_observation(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table = work / "observations.tsv"
        table.write_text("id\tunit\nR1\tmV\nR1\tuV\n")
        s = _open_wave25_study(self, input_files=[{"path":str(table), "role":"raw_table"}])
        lead, ref = s.lead, s.materials[0]
        s.roots.active_turns[lead.thread] = lead.turn
        for actor, text in (("row_reader","R1 occurs twice"), ("unit_reader","R1 has two different units")):
            s.conn.execute("INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,"
                           "metadata_verified) VALUES(?,?,?,?,?,1)", (actor,s.run_id,lead.thread,lead.thread,lead.turn))
            s.roots._child_turns[actor] = actor + "-turn"
            flagged = s.roots._call(dict(threadId=actor, turnId=actor+"-turn", callId=actor+"-flag",
                tool="gx_flag_counterevidence", arguments=dict(summary=text, source_refs=[ref], affected_object="R1")))
            call_id, args = actor + "-read", {"ref":flagged["flag_ref"]}
            s.call(lead, "gx_read_artifact", args, call_id)
            body = s.conn.execute("SELECT result_json FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                  (lead.thread, call_id)).fetchone()[0]
            s.roots.delivery._arrived(lead.thread, lead.turn, dict(type="dynamicToolCall", tool="gx_read_artifact",
                id=call_id, status="completed", success=True, arguments=args, contentItems=[dict(type="inputText",text=body)]))
        s.call(lead,"gx_close_run",{"conclusion":"The conflicting units remain unresolved.", "evidence_refs":[ref],
                                   "unresolved":["R1 is repeated with different units."]}, "close")
        v6_jobs.advance(s.conn,s.run_id)
        out = research_report.export(s.conn,s.run_id,work,{"test":True})
        result = json.loads(Path(out["result"]).read_text())
        self.assertEqual(result["counterevidence_provenance"],
                         {"reviewer_count":2, "original_document_count":1, "independent_experiment_count":None})
        self.assertEqual({i["summary"] for i in result["substantive_counterevidence"]},
                         {"R1 occurs twice","R1 has two different units"})
