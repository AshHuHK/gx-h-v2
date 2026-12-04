import unittest

from gx_core.p0 import evidence_statistics, v62_lead, v6_native
from gx_core.domain import ids
from . import test_v62b_goal_brief


class OptionalStatisticPacket(unittest.TestCase):
    def test_full_observation_or_its_warning_and_identity_survive_at_4096(self):
        conn, brief = test_v62b_goal_brief.ResearchBrief.brief(self, "deep")
        brief["goal"] += " More history." * 1200
        stats = evidence_statistics.project({"evidence_summary":[{"statistic":"mean","value":3.5,
                                             "n_received":3,"n_used":2}]}, "original")
        for length in (2, 8000):
            original={"artifact_ref":"original","status":"SUCCEEDED","node_id":"first-node","event":"v6.node.settled",
                      "source_job_id":"source-job","event_id":39,"sha256":"a"*64,"evidence_summary":stats,
                      "observation":{"warning":"Instrument condition not confirmed.","detail":"x"*length}}
            brief["observations"]=[original]
            _, delivered=v62_lead.deliver(conn, brief, 4096)
            self.assertLessEqual(len((v6_native.PREFIX+ids.canonical_json(delivered)).encode()),4096)
            row, = delivered["observations"]
            if length==2:
                self.assertEqual(row,original)
            for k in ("event_id","event","node_id","source_job_id","status","artifact_ref","evidence_summary"):
                self.assertEqual(row[k],original[k])
            self.assertEqual(row["observation"]["warning"],original["observation"]["warning"])

    def test_scoped_enzyme_readings_and_a_large_correction_share_the_same_turn(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import v62_reports
        from gx_core.persistence import store
        from .test_p0_root_delivery import Peer
        from .test_track22_batch1 import _complete_turn, _write_epistasis_inputs
        from .test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study
        from test_enzyme_pipeline_v3 import _run_review_node

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rows = [("WT", 1, "ctrl"), ("A", 2, "sa"), ("B", 2, "sb"), ("AB", 1, "rep1"),
                ("AB", 6, "rep2"), ("AB", 1, "rep1")]
        readings = [dict(variant_id=subject, value=value, row_id=row_id, unit="s^-1", source_ref="unreleased-plate-row",
                         stage="initial_rate_kinetics", endpoint="kcat", condition_key="fixture")
                    for subject, value, row_id in rows]
        files = _write_epistasis_inputs(work, {"records": readings})
        s = _open_wave25_study(self, extra_spec={"module_policy": {"brief_bytes": 4096}, "capability_collections": ["enzyme_activity"]},
                               input_files=[{"role": k, "path": str(v)} for k, v in files.items()])
        lead = s.lead
        inputs = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])
        refs = {i["role"]: i["artifact_ref"] for i in inputs["files"]}
        module = _open_adhoc_module(s, "blind", inputs=[refs["panel"]], communication="isolated")
        s.advance()
        blind = s.next_actor(module["scope"])
        s.call(lead, "gx_read_artifact", {"ref": refs["measurements"]}, "read")
        with store.transaction(s.conn):
            s.conn.execute("INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified)"
                           " VALUES ('reader',?,?,?,?,1)", (s.run_id, lead.thread, lead.thread, lead.turn))
        s.roots._child_turns["reader"] = "reader-turn"
        s.roots.active_turns[lead.thread] = lead.turn
        correction = "changed " + "x" * 3182
        flag = s.roots._call(dict(threadId="reader", turnId="reader-turn", callId="submit", tool="gx_flag_counterevidence",
                                  arguments=dict(summary=correction, source_refs=[refs["measurements"]], affected_object="AB")))
        def invoke(tool, args):
            return s.call(lead, tool, args, "jobdecision")
        with patch("test_enzyme_pipeline_v3.lead", return_value=invoke):
            job = _run_review_node(s.conn, s.run_id, s.state, capability="enzyme-epistasis-review",
                                   inputs=[refs[k] for k in files], branch_name="review", node_name="measure")
        self.assertEqual(job["status"], "SUCCEEDED")
        _complete_turn(s.roots, lead.thread, lead.turn)
        s.advance()
        lead = s.next_actor("run")
        root = s.roots._binding(lead.thread)
        self.assertNotIn(job["result_ref"], s.brief(blind)["evidence_refs"])
        self.assertNotIn("unreleased-plate-row", ids.canonical_json(s.brief(blind)))
        with self.assertRaises(ScopeDenied):
            s.call(blind, "gx_read_artifact", {"ref": job["result_ref"]}, "hidden-output")
        wire, _ = v6_native.acknowledged_brief(s.conn, root, lead.turn)
        self.assertLessEqual(len(root["brief"].encode()), 4096)
        def measured(packet):
            return next(r for o in packet["observations"] for r in o.get("evidence_summary", ()) if r["subject"]=="AB")
        actual = measured(s.brief(lead))
        self.assertEqual([actual[k] for k in ("n_received", "n_located", "n_used", "value", "min", "max")], [3, 2, 2, 3.5, 1, 6])
        self.assertEqual(measured(wire), actual)
        self.assertEqual(actual["artifact_ref"], job["result_ref"])
        peer = Peer(s.conn, s.run_id)
        peer.turns = [{"id": lead.turn, "status": "inProgress", "items": []}]
        def rpc(method, params):
            if method == "thread/read":
                return {"thread": {"id": lead.thread, "status": {"type": "active"}}}
            return peer._request(method, params)
        with patch.object(s.roots, "_claim", return_value=root), patch.object(s.roots, "_materialize", return_value=lead.thread), \
                patch.object(s.roots, "_restore_transport_turn", return_value=dict(root, turn_id=lead.turn)), \
                patch.object(s.roots, "_request", side_effect=rpc):
            s.roots.dispatch(lead.task_id)
            sent = len(peer.sent)
            s.roots.dispatch(lead.task_id)
            self.assertEqual(len(peer.sent), sent)
        self.assertTrue(v62_reports.delivered_corrections(s.conn, s.run_id, "run", 1))
        self.assertTrue(any(c["fingerprint"] == flag["fingerprint"] for c in wire.get("substantive_counterevidence", ())) or sent)
        for method, params in peer.sent:
            self.assertEqual((method, params["expectedTurnId"]), ("turn/steer", lead.turn))
            self.assertLessEqual(len(params["input"][0]["text"].encode()),4096)
