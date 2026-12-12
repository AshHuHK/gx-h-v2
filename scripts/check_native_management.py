"""Loopback checks for live steering, delivery, recovery and detached work."""
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import threading
import time
import traceback

repo = Path(__file__).resolve().parents[1]
os.environ["PATH"] = str(repo / ".venv/bin") + os.pathsep + os.environ["PATH"]
for key in list(os.environ):
    if key.startswith(("GX_", "OPENAI_", "KIMI_", "MOONSHOT_")) or key == "CODEX_API_KEY":
        del os.environ[key]
private = tempfile.TemporaryDirectory(prefix="gx-local-management-")
home = Path(private.name)
(home / "codex").mkdir()
os.environ.update(HOME=str(home), CODEX_HOME=str(home / "codex"), XDG_CACHE_HOME=str(home / ".cache"))
sys.path[:0] = [str(repo / "acceptance"), str(repo / "gx-h"), str(repo)]
import native_probe as native
from gx_core.p0 import codex_runtime
from gx_core.hostobs import codex_pin

if not __debug__:
    raise RuntimeError("Keep assertions enabled")
native._proxy_preflight()
start = time.perf_counter()
binary = codex_runtime.resolve()
first = (time.perf_counter() - start) * 1000
samples = []
for _ in range(50):
    start = time.perf_counter()
    assert codex_runtime.resolve() == binary
    samples.append((time.perf_counter() - start) * 1000)
info = codex_runtime._check_version.cache_info()
assert info.hits == 50 and info.misses == 1
assert codex_runtime.verified_version() == codex_pin.VERSION
report = dict(candidate=codex_pin.VERSION, binary_sha256=codex_pin.BINARY_SHA256,
              provider="localhost scripted Responses", first_resolve_ms=round(first, 3),
              cached_resolve_median_ms=round(median(samples), 3), cache=info._asdict(), cases={})
for name in ("session", "goal", "goal_update", "kill", "compact_local", "child",
             "child_default_tools", "steer", "gx_delivery_loss", "gx_job_wait"):
    with tempfile.TemporaryDirectory(prefix="gx-mgmt-") as scratch:
        peer = native.Peer()
        worker = threading.Thread(target=peer.serve_forever, daemon=True)
        worker.start()
        probe = native.Probe(Path(scratch) / name, binary, peer)
        result = {"test": name}
        row = report["cases"][name] = {}
        try:
            if name == "steer":
                probe.connect()
                tid = probe.thread()
                samples = []
                for i in range(5):
                    peer.scenario("steer_then_tool")
                    peer.gate.clear()
                    before = len(peer.rows)
                    turn = probe.start_turn(tid, "Test live control")
                    native.await_request(probe, before)
                    wrong = probe.error("turn/steer", {"threadId":tid, "expectedTurnId":"wrong",
                                                        "input":native.text("GX_WRONG_TURN_MARKER")})
                    t0 = time.monotonic()
                    probe.rpc("turn/steer", {"threadId":tid, "expectedTurnId":turn,
                                              "input":native.text(f"{native.STEER} sample {i}")})
                    ack = time.monotonic()
                    peer.gate.set()
                    probe.finish(tid, turn)
                    seen = [r for r in peer.rows[before:] if i in r["steer_samples"]]
                    assert not any(r["wrong_target_in_input"] for r in peer.rows)
                    assert seen and len(probe.callbacks) == i + 1 and probe.callbacks[-1]["turn"] == turn
                    samples.append(dict(wrong_turn_code=wrong["code"], ack_ms=round(1000*(ack-t0),3),
                                        seen_ms=round(1000*(seen[0]["t"]-t0),3)))
                row["steer_samples"]=samples
            else:
                native.CASES[name](probe, result)
            if name in ("goal", "goal_update"):
                row["update_goal_declared"] = [r["goal_namespaces"] for r in peer.rows]
                row["settled"] = (result.get("spent") or result.get("goal"))["status"]
            if name == "gx_delivery_loss":
                row["original_messages"] = len(result["history_client_ids"])
            if name == "gx_job_wait":
                row["model_requests_while_waiting"] = result["model_requests_while_waiting"]
                row["wake_reused"] = result["wake"]["turn_id"] == result["replayed_wake"]["turn_id"]
            assert all(r["wire_effort"] == "xhigh" for r in peer.rows), "wire effort"
            row["status"] = "pass"
        except Exception as exc:
            row.update(status="fail", kind=type(exc).__name__, site=traceback.extract_tb(exc.__traceback__)[-1].lineno)
            traceback.print_exc(limit=3, file=sys.stderr)
        finally:
            peer.gate.set()
            probe.close()
            peer.shutdown()
            peer.server_close()
            worker.join(3)
        row["requests"] = len(peer.rows)
        row["callbacks"] = len(probe.callbacks)
        for key in ("wake_turn_status", "host_pause", "wake_goal_tool_declared",
                    "observed_to_request_ms", "wake_to_request_ms", "wake_receipt_ms", "paused_requests", "recovered_status", "explicit_interrupt_status",
                    "parent_model_tokens", "child_model_tokens", "preexisting_turns_after_restart"):
            if key in result:
                row[key] = result[key]
        print(name, row, file=sys.stderr, flush=True)
print(json.dumps(report, indent=2))
private.cleanup()
sys.exit(any(v["status"] != "pass" for v in report["cases"].values()))
