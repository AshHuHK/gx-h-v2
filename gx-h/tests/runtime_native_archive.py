"""Recover a real V2 parent's received agent messages after replacing App Server."""
import json
from pathlib import Path
import sys
import tempfile
import threading

REPO=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(REPO/"acceptance"),str(REPO/"gx-h")]
from native_probe import Peer, Probe, await_request
from native_probe_peer import tool
from gx_core.p0 import evidence_delivery, schema
from gx_core.p0.roots import Roots
from gx_core.persistence import records, store


class WaitingParent(Peer):
    def item(self,row,n):
        if self.plan=="spawn" and not row["child"] and n==2:
            return tool("wait_agent",{"timeout_ms":10000},row["id"],"collaboration")
        return super().item(row,n)


def run():
    peer=WaitingParent()
    server=threading.Thread(target=peer.serve_forever,daemon=True)
    server.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work=Path(tmp)
            p=Probe(work/"transport",None,peer)
            conn=store.open_store(work/"gx.db")
            try:
                schema.install(conn)
                rid=records.create_run(conn,objective="Record the returned native reply",project_ref="test",actor="test")
                p.connect()
                first=p.client.transport.process.pid
                parent=p.thread()
                conn.execute("""INSERT INTO p0_roots(root_key,run_id,thread_id,cwd,role,model,effort,brief,state,pool_id)
                    VALUES('lead',?,?,?,'main','fixture','low','','bound','oauth')""",(rid,parent,str(p.cwd)))
                roots=Roots(conn,run_id=rid,cwd=work)
                peer.scenario("spawn")
                peer.gate.clear()
                turn=p.start_turn(parent,"Perform the independent reading.")
                await_request(p,0)
                p.goal(parent,objective="Read the local paper",status="active",tokenBudget=8000)
                peer.gate.set()
                p.finish(parent,turn)
                p.close()
                p.connect()
                second=p.client.transport.process.pid
                assert first!=second
                roots._pool_homes["oauth"]=p.home
                roots.clients["oauth"]=p.client
                p.rpc("thread/resume",{"threadId":parent,"excludeTurns":True})
                def receipts():
                    roots.delivery.reconcile(parent)
                    return [json.loads(r[0]) for r in conn.execute("SELECT payload_json FROM events WHERE kind=?",
                                                                   (evidence_delivery.NATIVE_RECEIVED,))]
                recovered=receipts()
                assert recovered==receipts()
                answer=[r for r in recovered if r["phase"]=="FINAL_ANSWER" and r["payload"]=="Child sample complete"]
                assert len(answer)==1 and answer[0]["native_item_id"].startswith("amsg_"),[(r["phase"],r["native_item_id"]) for r in recovered]
                return {"pids":[first,second],"recovered_item":answer[0]["native_item_id"],
                        "phase":answer[0]["phase"],"content":answer[0]["payload"],"pool":answer[0]["pool_id"],
                        "observed_parent":parent,"backend":"loopback"}
            finally:
                p.close()
                conn.close()
    finally:
        peer.shutdown()
        peer.server_close()
        server.join()


if __name__=="__main__":
    print(json.dumps(run(),indent=2))
