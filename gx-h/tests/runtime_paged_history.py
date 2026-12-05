"""Exercise the real pinned App Server across process replacement using a loopback model."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "acceptance"), str(REPO / "gx-h")]
from native_probe import Peer, Probe
from gx_core.p0.root_delivery import RootDelivery


def run():
    peer = Peer()
    server = threading.Thread(target=peer.serve_forever, daemon=True)
    server.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            p = Probe(Path(directory) / "transport", None, peer)
            try:
                p.connect()
                first_pid = p.client.transport.process.pid
                tid = p.thread()
                size = 880 * 1024
                body = "z" * size
                expected = [p.turn(tid, body) for _ in range(21)]
                p.close()
                p.connect()
                second_pid = p.client.transport.process.pid
                assert first_pid != second_pid
                response = p.rpc("thread/resume", {"threadId": tid, "excludeTurns": True})
                assert response["thread"]["id"] == tid and response["thread"]["turns"] == []
                # Use the same paging methods used by the GX cold-recovery path.
                delivery = RootDelivery.__new__(RootDelivery)
                delivery.roots = SimpleNamespace(_request=p.rpc)
                turns = list(delivery._pages("thread/turns/list", {
                    "threadId": tid, "sortDirection": "asc", "itemsView": "notLoaded", "limit": 8}))
                assert [t["id"] for t in turns] == expected
                for turn in turns:
                    items = [r["item"] for r in delivery._turn_items(tid, turn["id"], "oauth")]
                    messages = [i for i in items if i["type"] == "userMessage"]
                    assert len(messages) == 1 and messages[0]["content"][0]["text"] == body
                return {"pids": [first_pid, second_pid], "turns": len(turns),
                        "user_bytes_per_turn": size, "user_bytes_recovered": size * len(turns),
                        "backend": "loopback", "api": ["thread/turns/list", "thread/items/list"]}
            finally:
                p.close()
    finally:
        peer.shutdown()
        peer.server_close()
        server.join()


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
