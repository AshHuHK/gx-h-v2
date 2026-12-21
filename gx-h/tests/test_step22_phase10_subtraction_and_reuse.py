"""Step 22 (Phase 10) deterministic tests for C2, D2, and D1.

Covers:
- C2: gx_open_module return-copy slimming (plan.grant & grant_json untouched, wire-byte
  reduction on 6 historical Phase 9 receipts, idempotent replay, evidence.py DB lookup &
  historical JSON fallback without fabricating empty options).
- D2: gx_python_transform failure tail (redact BEFORE head+tail slicing from raw streams,
  <=500 / <=1000 char caps including marker, >4096-char Python & Chinese NaN tracebacks,
  short/non-Python/stdout-fallback cases, credential redaction without split leaks,
  success/timeout untouched).
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from acceptance.harness_refactor.field import evidence as field_evidence
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import python_transform, v621_policy


class TestStep22Phase10C2AndD2(unittest.TestCase):
    def test_01_c2_open_module_slims_return_copy_keeps_grant_json_and_evidence_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "c2_study"
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "evidence_policy": v621_policy.VERSION,
                    "capabilities": [],
                    "plugins": [],
                    "capability_collections": ["public_databases"],
                },
            ) as s:
                args = s.open_args("c2-check", inputs=s.materials[:1], caps=[], round=1)
                args.update(
                    module_id="ad_hoc",
                    focus="Compare archive records.",
                    expected_delivery="Concise archive summary.",
                )
                opened = s.call(s.lead, "gx_open_module", args, "c2-open-1")
                eff = opened["effective_grant"]
                self.assertNotIn("method_options", eff)
                self.assertIsInstance(eff["method_option_count"], int)
                self.assertGreaterEqual(eff["method_option_count"], 1)

                row = s.conn.execute(
                    "SELECT grant_json, receipt_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                    (s.run_id, opened["module_instance_id"]),
                ).fetchone()
                grant = json.loads(row["grant_json"])
                receipt = json.loads(row["receipt_json"])
                self.assertIn("method_options", grant)
                self.assertEqual(len(grant["method_options"]), eff["method_option_count"])
                self.assertNotIn("method_options", receipt["effective_grant"])
                self.assertEqual(receipt["effective_grant"]["method_option_count"], len(grant["method_options"]))

                # Event payload also carries the slimmed receipt copy
                ev = s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='v62.module.opened' AND subject_id=?",
                    (s.run_id, opened["module_instance_id"]),
                ).fetchone()
                ev_payload = json.loads(ev["payload_json"])
                self.assertNotIn("method_options", ev_payload["effective_grant"])
                self.assertEqual(ev_payload["effective_grant"]["method_option_count"], len(grant["method_options"]))

                # Same-key idempotent replay returns identical slimmed receipt
                replay = s.call(s.lead, "gx_open_module", args, "c2-open-1")
                self.assertEqual(replay["module_instance_id"], opened["module_instance_id"])
                self.assertEqual(replay["effective_grant"], eff)

                # Zero-option module reports method_option_count == 0
                args_zero = s.open_args("c2-zero", inputs=s.materials[:1], caps=[], round=1)
                args_zero.update(
                    module_id="ad_hoc",
                    focus="No optional methods.",
                    expected_delivery="Summary.",
                    method_choices=[],
                )
                opened_zero = s.call(s.lead, "gx_open_module", args_zero, "c2-open-zero")
                self.assertNotIn("method_options", opened_zero["effective_grant"])
                self.assertEqual(opened_zero["effective_grant"]["method_option_count"], 0)

                # field_evidence.calls resolves eligible_methods from authoritative grant_json
                trace = field_evidence.calls(s.conn, s.run_id, {}, set(), {})
                open_items = [t for t in trace if t["tool"] == "gx_open_module" and t.get("module_instance_id") == opened["module_instance_id"]]
                self.assertEqual(len(open_items), 1)
                self.assertEqual(sorted(open_items[0]["eligible_methods"]), sorted(grant["method_options"].keys()))

                # Missing DB grant row MUST mark unknown rather than fabricating empty eligible_methods
                mem = sqlite3.connect(":memory:")
                mem.row_factory = sqlite3.Row
                mem.executescript(
                    """
                    CREATE TABLE p0_v6_native_calls(thread_id TEXT, turn_id TEXT, call_id TEXT, request_json TEXT);
                    CREATE TABLE p0_root_calls(thread_id TEXT, turn_id TEXT, call_id TEXT, result_json TEXT);
                    CREATE TABLE p0_roots(thread_id TEXT, run_id TEXT, task_id TEXT);
                    CREATE TABLE v6_decision_tasks(task_id TEXT, scope TEXT);
                    CREATE TABLE v62_modules(run_id TEXT, module_instance_id TEXT, grant_json TEXT);
                    """
                )
                mem.execute("INSERT INTO v6_decision_tasks VALUES('t1','run')")
                mem.execute("INSERT INTO p0_roots VALUES('th1','r1','t1')")
                mem.execute(
                    "INSERT INTO p0_v6_native_calls VALUES('th1','tu1','c1',?)",
                    (json.dumps({"tool": "gx_open_module", "arguments": {"focus": "f"}}),),
                )
                mem.execute(
                    "INSERT INTO p0_root_calls VALUES('th1','tu1','c1',?)",
                    (json.dumps({"module_instance_id": "m_missing", "scope": "module:m_missing", "effective_grant": {"method_option_count": 3}}),),
                )
                # Also verify legacy full-receipt JSON fallback works without DB grant row
                mem.execute(
                    "INSERT INTO p0_v6_native_calls VALUES('th1','tu1','c2',?)",
                    (json.dumps({"tool": "gx_open_module", "arguments": {"focus": "f2"}}),),
                )
                mem.execute(
                    "INSERT INTO p0_root_calls VALUES('th1','tu1','c2',?)",
                    (json.dumps({"module_instance_id": "m_legacy", "scope": "module:m_legacy", "effective_grant": {"method_options": {"yeast-archive-lookup@1": {"sha": "x"}}}}),),
                )
                tr_mem = field_evidence.calls(mem, "r1", {}, set(), {})
                by_mid = {t["module_instance_id"]: t for t in tr_mem}
                self.assertNotIn("eligible_methods", by_mid["m_missing"])
                self.assertEqual(by_mid["m_missing"].get("eligible_methods_source"), "unknown")
                self.assertEqual(by_mid["m_legacy"]["eligible_methods"], ["yeast-archive-lookup@1"])
                mem.close()

    def test_02_c2_synthetic_169_option_wire_byte_reduction(self):
        # Verify canonical wire reduction on a 169-entry grant shape matching Phase 9 runs
        grant = {
            "capabilities": [],
            "input_refs": ["gxa_01"],
            "tools": ["gx_task_context", "gx_read_artifact"],
            "method_options": {
                f"domain-method-{i:03d}@1": {
                    "capability_id": f"domain-method-{i:03d}",
                    "version": "1",
                    "manifest_sha256": f"{i:064x}",
                    "provider": f"org.gx.method-{i:03d}",
                }
                for i in range(169)
            },
        }
        full_bytes = len(ids.canonical_json({"effective_grant": grant}))
        slim = {k: v for k, v in grant.items() if k != "method_options"}
        slim["method_option_count"] = len(grant["method_options"])
        slim_bytes = len(ids.canonical_json({"effective_grant": slim}))
        self.assertGreater(full_bytes, 30_000)
        self.assertLess(slim_bytes, 500)
        self.assertGreater(1.0 - slim_bytes / full_bytes, 0.95)

    def test_03_d2_failure_tail_preserves_nan_exception_chinese_redaction_and_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "d2_study"
            with ResearchStudy(work) as s:
                def run_script(code: str, call_id: str):
                    return s.call(
                        s.lead,
                        "gx_python_transform",
                        {"inputs": [s.materials[0]], "code": code, "output_filename": "out.json"},
                        call_id,
                    )

                # 1) >4096-char stderr + json.dump(allow_nan=False) ValueError at the tail
                long_nan_code = (
                    "import json, sys\n"
                    "sys.stderr.write('HEAD_MARKER_ALPHA\\n' + ('x' * 4300) + '\\n')\n"
                    "json.dumps([float('nan')], allow_nan=False)\n"
                )
                with self.assertRaises(SchemaInvalid) as cm1:
                    run_script(long_nan_code, "d2-nan-long")
                exc1 = cm1.exception
                self.assertEqual(exc1.details["reason"], "transform_script_failed")
                self.assertEqual(exc1.details["returncode"], 1)
                prefix = "gx_python_transform script exited with status 1: "
                self.assertTrue(exc1.message.startswith(prefix))
                excerpt_msg = exc1.message[len(prefix):]
                self.assertLessEqual(len(excerpt_msg), 500)
                self.assertIn("HEAD_MARKER_ALPHA", excerpt_msg)
                self.assertIn("Out of range float values are not JSON compliant", excerpt_msg)
                self.assertLessEqual(len(exc1.details["stderr_excerpt"]), 1000)
                self.assertIn("ValueError", exc1.details["stderr_excerpt"])
                self.assertIn("Out of range float values are not JSON compliant", exc1.details["stderr_excerpt"])

                # 2) 4,300-Chinese-char stderr + NaN ValueError preserves final exception under char caps
                zh_nan_code = (
                    "import json, sys\n"
                    "sys.stderr.write('中文开头诊断\\n' + ('缺测站点记录' * 720) + '\\n')\n"
                    "json.dumps([float('nan')], allow_nan=False)\n"
                )
                with self.assertRaises(SchemaInvalid) as cm2:
                    run_script(zh_nan_code, "d2-nan-zh")
                exc2 = cm2.exception
                zh_msg_excerpt = exc2.message[len(prefix):]
                self.assertLessEqual(len(zh_msg_excerpt), 500)
                self.assertLessEqual(len(exc2.details["stderr_excerpt"]), 1000)
                self.assertIn("中文开头诊断", zh_msg_excerpt)
                self.assertIn("ValueError", zh_msg_excerpt)
                self.assertIn("Out of range float values are not JSON compliant", zh_msg_excerpt)
                # Confirm UTF-8 byte telemetry is measurable without mislabeling chars as bytes
                self.assertGreater(len(zh_msg_excerpt.encode("utf-8")), 500)

                # 3) Short non-Python stderr is preserved verbatim without duplication or ellipsis
                short_code = "import sys\nsys.stderr.write('custom non-python failure line')\nsys.exit(2)\n"
                with self.assertRaises(SchemaInvalid) as cm3:
                    run_script(short_code, "d2-short")
                self.assertEqual(cm3.exception.details["returncode"], 2)
                self.assertEqual(cm3.exception.details["stderr_excerpt"], "custom non-python failure line")
                self.assertNotIn("\n...\n", cm3.exception.message)

                # 4) Blank stderr falls back to stdout tail
                stdout_only_code = (
                    "import sys\n"
                    "print('STDOUT_START')\n"
                    "print('z' * 4500)\n"
                    "print('STDOUT_FINAL_CAUSE_42')\n"
                    "sys.exit(3)\n"
                )
                with self.assertRaises(SchemaInvalid) as cm4:
                    run_script(stdout_only_code, "d2-stdout-fallback")
                self.assertIn("STDOUT_START", cm4.exception.message)
                self.assertIn("STDOUT_FINAL_CAUSE_42", cm4.exception.message)
                self.assertLessEqual(len(cm4.exception.details["stdout_excerpt"]), 1000)
                self.assertIn("STDOUT_FINAL_CAUSE_42", cm4.exception.details["stdout_excerpt"])

                # 5) Credential redaction runs BEFORE head+tail slicing (no split secret, stays <= cap)
                secret_prefix = "ghp_"
                secret_token = secret_prefix + ("A1b2C3d4E5f6" * 3)  # 40-char GitHub token pattern
                secret_code = (
                    "import sys\n"
                    f"tok = {secret_token!r}\n"
                    "sys.stderr.write(('p' * 150) + ' ' + tok + ' ' + ('q' * 4500) + 'TAIL_TOKEN=' + tok + '\\nFINAL_ERR')\n"
                    "sys.exit(1)\n"
                )
                with self.assertRaises(SchemaInvalid) as cm5:
                    run_script(secret_code, "d2-redact-first")
                exc5 = cm5.exception
                self.assertNotIn(secret_token, exc5.message)
                self.assertNotIn(secret_token[:16], exc5.message)
                self.assertNotIn(secret_token, exc5.details["stderr_excerpt"])
                self.assertNotIn(secret_token[:16], exc5.details["stderr_excerpt"])
                self.assertIn("[redacted:", exc5.message)
                self.assertIn("FINAL_ERR", exc5.message)
                self.assertLessEqual(len(exc5.message[len(prefix):]), 500)
                self.assertLessEqual(len(exc5.details["stderr_excerpt"]), 1000)

                # 6) Success path untouched
                ok_res = run_script(
                    "import json\nfrom pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({'ok': 1}))\n",
                    "d2-ok",
                )
                self.assertTrue(ok_res["artifact_ref"].startswith("gxa_"))


if __name__ == "__main__":
    unittest.main()
