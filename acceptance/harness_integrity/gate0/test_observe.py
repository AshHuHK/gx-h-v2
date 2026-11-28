import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import observe


class OfficialWindow(unittest.TestCase):
    def test_nested_callbacks_require_matching_official_success_and_stored_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            logs = work / "codex/sessions"
            logs.mkdir(parents=True)
            thread, turn, tool = "test-thread", "test-turn", "gx_query_catalog"
            rows = [
                {"type": "session_meta", "payload": {"id": thread, "model_provider": "openai", "cli_version": "0.169.0"}},
                {"type": "turn_context", "payload": {"turn_id": turn}},
            ]
            snapshot = {"turns": {turn: {"thread_id": thread, "acknowledged_seconds": 2}}, "callbacks": {}}
            body = '{"items":[]}'
            for case, elapsed, success, returned in (
                    ("good", 60, True, body), ("late", 60.001, True, body),
                    ("refused", 3, True, body), ("error", 4, False, body), ("different", 5, True, "{}")):
                key = thread + "/" + case
                snapshot["callbacks"][key] = {"turn_id": turn, "tool": tool, "call_id": case,
                    "refusal": case == "refused", "observed_seconds": elapsed,
                    "result_sha256": hashlib.sha256(body.encode()).hexdigest()}
                rows.append({"type": "event_msg", "payload": {"type": "item_completed", "thread_id": thread,
                    "turn_id": turn, "item": {"type":"DynamicToolCall","id":case,"tool":tool,
                    "status":"completed" if success else "failed","success":success,
                    "content_items":[{"type":"input_text","text":returned}]}}})
            (logs / "example.jsonl").write_text("".join(json.dumps({**r, "timestamp": "fixture"})+"\n" for r in rows))
            observe.official_history(work, snapshot)
            observe.grade(snapshot)
            self.assertEqual(snapshot["gate_0"]["confirmed_by_official_rollout"], ["good"])
            snapshot["prior_turns"] = [turn]
            observe.grade(snapshot)
            self.assertFalse(snapshot["gate_0"]["matching_calls"])

    def test_resumes_preserve_earlier_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            first = observe.next_record(work, False)
            first.write_text("original")
            second = observe.next_record(work, True)
            second.write_text("first resume")
            third = observe.next_record(work, True)
            self.assertNotIn(third, [first, second])
            self.assertEqual(first.read_text(), "original")
            self.assertEqual(second.read_text(), "first resume")


if __name__ == "__main__":
    unittest.main()
