"""Exercise the archived closing CLI fixture with current instance and handoff semantics."""
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.closing.test_closeout import Study, insufficient
from acceptance.v62a.interleavings_fixture import draft
from gx_core.p0 import evidence_delivery, research_closeout, v62_sources


class CloseoutInstancesCLI(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_matching_doi_and_passage_requires_the_designated_source_instance(self):
        xml = ("<article><front><article-meta><article-id pub-id-type='doi'>10.1234/local</article-id>"
               "</article-meta></front><body><sec id='methods'><p>Instruments were read concurrently."
               "</p></sec></body></article>")
        files = []
        for role in ("original", "second"):
            path = self.work / (role + ".xml")
            path.write_text(xml)
            files.append({"path":str(path), "role":role})
        with Study(self.work, spec_updates={"input_files":files}) as s:
            original, second = s.materials
            def body(ref):
                reply = s.call(s.lead, "gx_read_source", {"source_ref":ref}, "index-"+ref)
                return next(p["segment_id"] for p in reply["segments"] if p["label"].endswith("/p"))
            segment = body(original)
            s.call(s.lead, "gx_link_core_material", {"ref":original, "segment_id":segment,
                   "reason":"Check these methods."}, "designate")
            s.call(s.lead, "gx_read_source", {"source_ref":second,"segment_id":body(second)}, "read-second")
            self.assertFalse(evidence_delivery.original_inspected(
                s.conn, s.run_id, v62_sources.head_seq(s.conn), "LEAD", original, segment))
            answer = s.call(s.lead, "gx_decide_revision", insufficient(), "close")
            self.assertEqual(answer["outcome"], "core_evidence_available")
            self.assertEqual([(r["ref"],r["state"]) for r in answer["materials"]], [(original,"acquired_unread")])
            s.call(s.lead, "gx_read_source", {"source_ref":original,"segment_id":segment}, "read-original")
            self.assertIn("decision_ref", s.call(s.lead, "gx_decide_revision", insufficient(), "finish"))

    def test_received_module_report_resolves_designation_and_join_without_reopening(self):
        grant = {"research_modules":["data_inventory@1"],"capabilities":["tl1a-coordinate-quality@1"],
                 "plugins":["org.gx.protein@0.2.0"]}
        with Study(self.work, spec_updates=grant) as s:
            opened = s.open("paired", inputs=s.materials, caps=[])
            worker = s.bind(opened["task_id"])
            question = "Are local controls missing?"
            s.call(worker, "gx_link_core_material", {"ref":opened["module_instance_id"], "question":question,
                   "reason":"The module compared the local instruments."}, "nominate")
            s.call(s.lead, "gx_watch_join", {"key":"local", "question":question, "mode":"all",
                   "ports":[{"slot":"paired-record", "required":True, "alternatives":[
                       {"module_instance_id":opened["module_instance_id"],"output_name":"report"}]}]}, "join")
            s.call(s.lead, "gx_decide_revision", {"decision":draft()}, "await")
            s.call(worker, "gx_read_artifact", {"ref":s.materials[0]}, "read-record")
            sent = s.report(worker, s.materials[0], text="The two instruments measured the same interval.")
            lead = s.next_actor("run")
            brief = s.brief(lead)
            self.assertEqual(brief["research_joins"][0]["state"], "SATISFIED")
            self.assertEqual({m["ref"] for m in brief["core_materials"]}, {sent["report_ref"]})
            cursor = v62_sources.head_seq(s.conn)
            self.assertFalse(evidence_delivery.original_inspected(s.conn, s.run_id, cursor, "LEAD", sent["report_ref"]))
            self.assertEqual(evidence_delivery.material_review(s.conn, s.run_id, cursor, "LEAD", sent["report_ref"], None),
                             "delegated_summary_received")
            question_id = brief["research_joins"][0]["question_id"]
            self.assertIn("decision_ref", s.call(lead, "gx_decide_revision", insufficient(question_id), "close"))
            self.assertFalse(research_closeout.observed_prompt(s.conn,s.run_id))
            s.advance()
            self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status":"CLOSED"}])
