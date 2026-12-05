"""Real App Server replacement and GX read receipts, using only a loopback model."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "acceptance"), str(REPO / "gx-h"), str(REPO)]
from native_probe import Peer, Probe
from native_probe_peer import tool
from gx_core.p0 import evidence_delivery as evidence, v62_sources
from acceptance.v62a.interleavings_fixture import Actor
from acceptance.v622.test_close import SurveyedStudy
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class Reader(Peer):
    refs = ()
    def item(self, row, n):
        if self.plan == "read" and n == 1:
            return tool("gx_read_source", {"source_ref": self.refs[0],"segment_id":"p1"}, row["id"])
        if self.plan == "read" and n == 2:
            return tool("gx_read_artifact", {"ref": self.refs[1]}, row["id"])
        return self.message(row["id"], "The source has been received.")


def run():
    case = unittest.TestCase()
    peer = Reader()
    server = threading.Thread(target=peer.serve_forever,daemon=True)
    server.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            p = Probe(work / "transport", None, peer)
            try:
                p.connect()
                first_pid = p.client.transport.process.pid
                def bind(study, task_id):
                    roots=study.roots
                    row=roots._claim(task_id)
                    spec = {"name":"gx_read_source","description":"Read the supplied notice.",
                            "inputSchema":{"type":"object","properties":{"source_ref":{"type":"string"},
                                           "segment_id":{"type":"string"}},"required":["source_ref"]}}
                    attachment = {"name":"gx_read_artifact","description":"Read the supplied attachment.",
                                  "inputSchema":{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"]}}
                    tid = p.thread(cwd=row["cwd"], environments=[], dynamicTools=[spec,attachment])
                    roots._bind(row,{"id":tid,"cwd":row["cwd"],"source":"appServer"})
                    study.lead=Actor(task_id,row["lease_id"],"run",tid,None)
                    return study.lead
                note = work / "notice.txt"
                note.write_text("Bay Street replaces Canal Street on Sundays.\n")
                second_note = work / "second.txt"
                second_note.write_text("The Friday timetable is unchanged.\n")
                with patch.object(SurveyedStudy,"bind",bind):
                    study = _open_wave25_study(case, input_files=[{"role":"notice","path":str(note)},
                                                                {"role":"source","path":str(second_note)}])
                tid = study.lead.thread
                peer.refs = study.materials
                previous = p.turn(tid,"Prepare to read the service notice.")
                p.close()
                p.connect()
                second_pid = p.client.transport.process.pid
                assert first_pid != second_pid
                history = p.rpc("thread/resume", {"threadId":tid, "excludeTurns":True})
                assert history["thread"]["id"] == tid
                assert any(t["id"] == previous for t in p.rpc("thread/turns/list",
                        {"threadId":tid,"itemsView":"notLoaded","limit":4})["data"])
                peer.scenario("read")
                receipts = []
                def inspected(name):
                    ref,segment = (peer.refs[0],"p1") if name=="gx_read_source" else (peer.refs[1],None)
                    return evidence.original_inspected(study.conn,study.run_id,v62_sources.head_seq(study.conn),
                                                       "LEAD",ref,segment)
                def callback(frame):
                    answer = study.roots._callback(frame)
                    assert answer["success"], answer
                    name=frame.message["params"]["tool"]
                    receipts.append((name,"produced",inspected(name)))
                    return answer
                def observe(frame):
                    msg = frame.message
                    data = msg.get("params", {})
                    if msg["method"] == "turn/started" or (data.get("item") or {}).get("type") == "dynamicToolCall":
                        study.roots._observe(frame)
                    if msg["method"]=="item/completed" and (data.get("item") or {}).get("type")=="dynamicToolCall":
                        name=data["item"]["tool"]
                        receipts.append((name,"typed_completed",inspected(name)))
                    p.notification(frame)
                p.client.on_server_request = callback
                p.client.on_notification = observe
                request=study.roots._binding(tid)["brief"]
                peer.gate.clear()
                delivery=study.roots.delivery
                pending,_=delivery._prepare(tid,request,"read-direct",False,False,"read-direct",None)
                current=p.rpc("turn/start",{"threadId":tid,"input":[{"type":"text","text":request}],
                    "clientUserMessageId":pending["client_id"]})["turn"]["id"]
                with store.transaction(study.conn):
                    delivery._ack(pending["event_id"],current)
                peer.gate.set()
                p.finish(tid,current)
                expected=[(name,stage,ok) for name in ("gx_read_source","gx_read_artifact")
                          for stage,ok in (("produced",False),("typed_completed",True))]
                assert receipts==expected, receipts
                raw = sum(e.get("method")=="rawResponseItem/completed" and e["generation"]==2 for e in p.log)
                assert raw == 0, raw
                return {"pids":[first_pid,second_pid],"previous_turn":previous,"read_turn":current,
                        "observations":receipts,"raw_events_after_restart":raw,"backend":"loopback"}
            finally:
                p.close()
                case.doCleanups()
    finally:
        peer.shutdown()
        peer.server_close()
        server.join()


if __name__=="__main__":
    print(json.dumps(run(),indent=2))
