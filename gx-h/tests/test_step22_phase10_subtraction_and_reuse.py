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
from acceptance.v62a.interleavings_fixture import branch as decision_branch, draft as decision_draft
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    harness_policy,
    manifest,
    python_transform,
    research_evidence,
    research_report,
    v6_claims,
    v6_goal,
    v62_maturity,
    v62_sources,
    v621_policy,
)
from gx_core.research import screening
from gx_core.persistence import store
from tests import test_v62_outputs as outputs_fixture
from tests.scripted_read_transport import ConfirmedCloseStudy
from tests.test_science_claim_recovery import ClaimStudy
from tests.test_v6_prospective_jobs import instrument_package
from contextlib import closing
from unittest.mock import patch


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

                # Verify actual wire-byte savings on the real gx_open_module receipt vs restored persisted grant_json
                restored_full_receipt = {**opened, "effective_grant": grant}
                slim_wire_bytes = len(ids.canonical_json(opened))
                full_wire_bytes = len(ids.canonical_json(restored_full_receipt))
                self.assertLess(slim_wire_bytes, full_wire_bytes)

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

                # Authoritative grant_json MUST win over legacy receipt method_options (including empty grant);
                # fallback to legacy receipt ONLY when DB grant row is missing; mark unknown when both are absent.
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
                cases = [
                    ("c1", "m_missing", {"method_option_count": 3}, None),
                    ("c2", "m_legacy", {"method_options": {"yeast-archive-lookup@1": {"sha": "x"}}}, None),
                    (
                        "c3",
                        "m_conflict_nonempty",
                        {"method_options": {"old-stale@1": {"sha": "o"}}},
                        {"method_options": {"persisted@1": {"sha": "p"}}},
                    ),
                    (
                        "c4",
                        "m_conflict_empty",
                        {"method_options": {"old-stale@1": {"sha": "o"}}},
                        {"method_options": {}},
                    ),
                ]
                for cid, mid, eff_g, db_grant in cases:
                    mem.execute(
                        "INSERT INTO p0_v6_native_calls VALUES('th1','tu1',?,?)",
                        (cid, json.dumps({"tool": "gx_open_module", "arguments": {"focus": mid}})),
                    )
                    mem.execute(
                        "INSERT INTO p0_root_calls VALUES('th1','tu1',?,?)",
                        (cid, json.dumps({"module_instance_id": mid, "scope": f"module:{mid}", "effective_grant": eff_g})),
                    )
                    if db_grant is not None:
                        mem.execute(
                            "INSERT INTO v62_modules VALUES('r1',?,?)",
                            (mid, json.dumps(db_grant)),
                        )
                tr_mem = field_evidence.calls(mem, "r1", {}, set(), {})
                by_mid = {t["module_instance_id"]: t for t in tr_mem}
                self.assertNotIn("eligible_methods", by_mid["m_missing"])
                self.assertEqual(by_mid["m_missing"].get("eligible_methods_source"), "unknown")
                self.assertEqual(by_mid["m_legacy"]["eligible_methods"], ["yeast-archive-lookup@1"])
                self.assertEqual(by_mid["m_conflict_nonempty"]["eligible_methods"], ["persisted@1"])
                self.assertEqual(by_mid["m_conflict_empty"]["eligible_methods"], [])
                mem.close()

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

                # 5) Credential redaction runs BEFORE head+tail slicing (exact full-stream redact->slice match)
                secret_prefix = "ghp_"
                secret_token = secret_prefix + ("A1b2C3d4E5f6" * 3)  # 40-char GitHub token pattern
                raw_secret_stderr = ("p" * 150) + " " + secret_token + " " + ("q" * 4500) + "TAIL_TOKEN=" + secret_token + "\nFINAL_ERR"
                secret_code = (
                    "import sys\n"
                    f"sys.stderr.write({raw_secret_stderr!r})\n"
                    "sys.exit(1)\n"
                )
                with self.assertRaises(SchemaInvalid) as cm5:
                    run_script(secret_code, "d2-redact-first")
                exc5 = cm5.exception
                expected_redacted, _ = screening.redact(raw_secret_stderr)
                expected_msg_excerpt = python_transform._head_tail_excerpt(expected_redacted, 500)
                expected_stderr_excerpt = python_transform._head_tail_excerpt(expected_redacted, 1000)
                self.assertEqual(exc5.message[len(prefix):], expected_msg_excerpt)
                self.assertEqual(exc5.details["stderr_excerpt"], expected_stderr_excerpt)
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


class TestStep22Phase10D1Matrix(ClaimStudy):
    def _measure(self, selection: str, *extra: str) -> str:
        br = dict(
            decision_branch(selection),
            hypothesis="Mean exceeds the reference.",
            alternative="Mean is at or below it.",
            method_family="Series",
            discriminating_observation="Mean of the specified readings.",
            budget_limits=dict(job_submissions=1, cpu_seconds=60),
        )
        node = dict(
            op="add_node",
            branch="local:" + selection,
            node="local:sample",
            capability=outputs_fixture.METHOD,
            inputs=[self.source],
            parameters={"selection": selection},
            depends_on=[],
            question="Check sensitivity to sample selection.",
        )
        result = self.call(
            "gx_decide_revision",
            {
                "decision": dict(
                    mode="amend",
                    evidence_refs=[self.source, *extra],
                    ops=[br, node],
                    rationale="Test the prespecified sample selection.",
                )
            },
            "measure-" + selection,
        )
        job = self.s.settle(result["aliases"]["local:sample"])
        self.s.advance()
        self.next_lead()
        outputs = manifest.read_manifest(self.db, job["job_id"])["completion"]["outputs"]
        return next(o["artifact_ref"] for o in outputs if o["output_name"] == "mean.json")

    def _wake_next_lead(self, label: str) -> None:
        v6_goal.record_observation(self.db, self.run_id, self.source, source=label)
        self.s.advance()
        self.next_lead()

    def _add_published_review(self, *, claim_text: str, applicability: str, direction: str = "supports", target_claim_ref: str | None = None) -> str:
        review_ref = ids.new_id("review")
        payload = {
            "review_ref": review_ref,
            "source_ref": self.source,
            "claim": claim_text,
            "applicability": applicability,
            "direction": direction,
            "verdict": "SUPPORTED",
            "target_claim_ref": target_claim_ref,
            "scope": "run",
        }
        with store.transaction(self.db, transaction_owner="test.d1", operation="add_review", run_id=self.run_id):
            store.append_event(
                self.db,
                run_id=self.run_id,
                kind="v62.source.reviewed",
                actor="independent-reviewer",
                subject_kind="source_review",
                subject_id=review_ref,
                payload=payload,
                evidence_level="VERIFIED",
            )
        return review_ref

    def test_04_d1_1_scope_precision_and_explicit_metric_validation(self):
        ref = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, ref, "read-tr-scope")
        for idx, domain_scope in enumerate(
            (
                "November 1-10, 2024 UTC at GWN, BON, SXF",
                "Daytime minutes with solar zenith <= 80 degrees and [62, 80) bin",
                "Buffered reaction at pH 7.4 and 37 C",
            ),
            start=1,
        ):
            body = dict(self.base, level="open", scope=domain_scope, evidence_refs=[self.source, ref])
            staged = self.submit(f"scope-ok-{idx}", body)
            self.assertEqual(staged["status"], "PROPOSED")
            # Deterministic idempotent replay on the same call_id succeeds identically
            self.assertEqual(self.submit(f"scope-ok-{idx}", body), staged)
            ev = self.db.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.claim.staged' AND subject_id=?",
                (self.run_id, staged["claim_ref"]),
            ).fetchone()
            self.assertEqual(json.loads(ev[0])["claim"]["scope"], domain_scope)

        # Invalid explicit metric tag inside scope still fails with claim_metric
        bad_tag = self.submit(
            "scope-bad-metric",
            dict(self.base, level="open", scope="Stations matching {{metric:missing}}.", evidence_refs=[self.source]),
            rejected=("claim_metric", "scope"),
        )
        self.assertEqual(bad_tag["reason"], "claim_metric")

        # Directional statement & criteria still reject uncited bare numbers
        bad_stmt = self.submit(
            "stmt-bad-num",
            dict(self.base, level="limited_support", statement="Observed mean was 73.21.", evidence_refs=[ref]),
            rejected=("claim_number", "statement"),
        )
        # Shared helper: scopeless analysis does NOT falsely append claim_ground alongside statement claim_number
        self.assertNotIn(dict(field="level", reason="claim_ground"), bad_stmt.get("issues", []))

    def test_05_d1_2_three_case_matrix_and_four_row_mixed_citation_table(self):
        # 1) Unit guard check for non-analysis classes & mismatched computed job scope
        raw_input = {"source_class": "input", "record_nature": "unclassified", "output_provenance": {"applicability_scopes": []}}
        fixture_rec = {"source_class": "computed_result", "record_nature": "test_fixture", "output_provenance": {"applicability_scopes": []}}
        eng_rec = {"source_class": "execution_record", "record_nature": "engineering_record", "output_provenance": {"applicability_scopes": []}}
        mismatched_job = {"source_class": "computed_result", "record_nature": "analysis", "output_provenance": {"applicability_scopes": ["Date B"]}}
        for bad_src in (raw_input, fixture_rec, eng_rec, mismatched_job):
            self.assertFalse(v6_claims._exploratory_analysis_ground([bad_src], "Date A", registered=False))
        self.assertFalse(
            v6_claims._exploratory_analysis_ground(
                [{"source_class": "input", "record_nature": "analysis", "output_provenance": {"applicability_scopes": []}}, mismatched_job],
                "Date A",
                registered=False,
            )
        )

        # 2) Live ClaimStudy.submit (real gx_stage_claim) 6-case mixed-citation matrix:
        # Keep real transform analysis artifact, real entry/visibility/read validation, and real receipts;
        # mock ONLY v62_sources.claim_ground for self.source to supply reviewed_source_evidence records.
        tr_mix = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, tr_mix, "read-tr-mix")
        mix_stmt = "Cloud cover explains daytime irradiance contrast."
        mix_scope = "November 1-10, 2024 UTC; solar zenith <= 80 degrees"
        review_base = {
            "ref": self.source,
            "artifact_ref": self.source,
            "review_ref": "gxr_mock_review_1",
            "source_ref": self.source,
            "source_class": "reviewed_source_evidence",
            "record_nature": "formal_evidence",
            "verdict": "SUPPORTED",
            "direction": "supports",
            "claim": mix_stmt,
            "scope": "run",
            "output_provenance": {"nature": "formal_evidence", "applicability_scopes": []},
        }
        orig_cg = v62_sources.claim_ground
        active_review: dict[str, dict | None] = {"rec": None}

        def _cg(conn, run_id, ref, decision_scope, event_cursor, **kw):
            if ref == self.source and active_review["rec"] is not None:
                return dict(active_review["rec"])
            return orig_cg(conn, run_id, ref, decision_scope, event_cursor, **kw)

        base_mix = dict(self.base, level="limited_support", scope=mix_scope, statement=mix_stmt)
        with patch.object(v62_sources, "claim_ground", side_effect=_cg):
            # (1) Analysis alone -> exploratory PROPOSED with formal_grounding & evidence_note
            r_an = self.submit("mix-1-analysis", dict(base_mix, evidence_refs=[tr_mix]))
            self.assertEqual(r_an["status"], "PROPOSED")
            self.assertEqual(r_an["formal_grounding"], "ungrounded_exploratory")
            self.assertEqual(r_an["evidence_note"], v6_claims.EXPLORATORY_EVIDENCE_NOTE)

            # (2)-(3) Mismatched formal review alone, or mixed with analysis in BOTH orders -> rejected (claim_ground)
            active_review["rec"] = {**review_base, "applicability": "December 1-10, 2024 UTC"}
            self.submit("mix-2-mis", dict(base_mix, evidence_refs=[self.source]), rejected=("claim_ground", "level"))
            self.submit("mix-3a-an-mis", dict(base_mix, evidence_refs=[tr_mix, self.source]), rejected=("claim_ground", "level"))
            self.submit("mix-3b-mis-an", dict(base_mix, evidence_refs=[self.source, tr_mix]), rejected=("claim_ground", "level"))

            # (4) Matching supporting review + analysis in BOTH orders -> formal PROPOSED WITHOUT exploratory markers!
            active_review["rec"] = {**review_base, "applicability": mix_scope}
            r_m1 = self.submit("mix-4a-an-mat", dict(base_mix, evidence_refs=[tr_mix, self.source]))
            r_m2 = self.submit("mix-4b-mat-an", dict(base_mix, evidence_refs=[self.source, tr_mix]))
            for r_formal in (r_m1, r_m2):
                self.assertEqual(r_formal["status"], "PROPOSED")
                self.assertNotIn("formal_grounding", r_formal)
                self.assertNotIn("evidence_note", r_formal)

        # 3) Live ClaimStudy staging + adoption check:
        # Case A raw input rejected with updated non-leaking claim_ground hint
        raw_rej = self.submit("case-a-raw", dict(self.base, level="limited_support"), rejected=("claim_ground", "level"))
        self.assertIn("Raw inputs and execution records", raw_rej["error"])

        # Case B scopeless analysis with numeric domain scope stages PROPOSED with exploratory receipt & adopts insufficient
        tr_ref = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, tr_ref, "read-case-b")
        case_b_body = dict(
            self.base,
            level="limited_support",
            scope="November 1-10, 2024 UTC; solar zenith <= 80 degrees",
            statement="Clear-sky periods show negative closure residual.",
            evidence_refs=[tr_ref],
        )
        staged_b = self.submit("case-b-stage", case_b_body)
        self.assertEqual(staged_b["status"], "PROPOSED")
        self.assertEqual(staged_b["formal_grounding"], "ungrounded_exploratory")
        self.assertEqual(staged_b["evidence_note"], v6_claims.EXPLORATORY_EVIDENCE_NOTE)
        # Idempotent replay matches identically
        self.assertEqual(self.submit("case-b-stage", case_b_body), staged_b)

        # Case A2: registered claim revised without prediction MUST NOT fall back to exploratory path
        mean_ref = self._measure("all")
        self.s.read_json_artifact(self.lead, mean_ref, "read-mean-reg")
        pred = dict(
            target="analysis",
            data_refs=[self.source],
            observable="/metrics/reading",
            operator="gt",
            threshold=2,
            method=dict(
                capability=outputs_fixture.METHOD,
                output="mean.json",
                metric_id="reading",
                input_role="readings",
                parameters={"selection": "all"},
                unit="1",
            ),
        )
        reg_staged = self.submit(
            "case-a2-reg-stage",
            dict(
                self.base,
                level="open",
                statement="Mean reading exceeds registered threshold.",
                criteria="Compare mean reading against registered threshold.",
                prediction=pred,
            ),
        )
        self.call("gx_decide_revision", {"decision": decision_draft(evidence=[self.source, reg_staged["claim_ref"]])}, "adopt-reg")
        self._wake_next_lead("after-reg-adopt")
        reg_head = json.loads(
            self.db.execute(
                "SELECT document_json FROM hypothesis_revisions WHERE proposal_id=?",
                (reg_staged["claim_ref"],),
            ).fetchone()[0]
        )
        tr_reg = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, tr_reg, "read-tr-reg")
        # Revising registered claim WITHOUT prediction and citing only scopeless transform MUST reject (claim_ground)
        self.submit(
            "case-a2-omit-pred",
            dict(
                self.base,
                level="limited_support",
                previous_claim_ref=reg_head["claim_revision_id"],
                statement="Mean reading exceeds registered threshold.",
                criteria="Compare mean reading against registered threshold.",
                evidence_refs=[tr_reg],
            ),
            rejected=("claim_ground", "level"),
        )

        # Case B adoption publishes insufficient with supporting_refs=[] and exact numeric domain scope
        tr2 = self.transform()["artifact_ref"]
        self.s.read_json_artifact(self.lead, tr2, "read-tr2")
        staged_b2 = self.submit(
            "case-b-adopt-stage",
            dict(
                self.base,
                level="limited_support",
                scope="November 1-10, 2024 UTC; solar zenith <= 80 degrees",
                statement="Clear-sky periods show negative closure residual.",
                evidence_refs=[tr2],
            ),
        )
        self.call("gx_decide_revision", {"decision": decision_draft(evidence=[tr2, staged_b2["claim_ref"]])}, "adopt-b2")
        adopted_b2 = v6_claims.read_revision(self.db, self.run_id, staged_b2["claim_ref"])
        self.assertEqual(adopted_b2["publication"]["level"], "insufficient")
        self.assertEqual(adopted_b2["publication"]["proposed_level"], "limited_support")
        self.assertEqual(adopted_b2["publication"]["supporting_refs"], [])
        self.assertEqual(adopted_b2["scope"], "November 1-10, 2024 UTC; solar zenith <= 80 degrees")


class TestStep22Phase10D1OpenEnded(unittest.TestCase):
    def _open_ended_study(self):
        """Real open-ended study WITHOUT synthetic acquisition.json sidecars (matching Phase 9 SURFRAD)."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(outputs_fixture, "FIXTURE", instrument_package(work, False)))
        state = work / "state"
        with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
            run_id, source = outputs_fixture.start_series_goal(
                self,
                conn,
                work,
                effort="medium",
                extra_spec=dict(
                    objective="Open-ended series analysis without synthetic acquisition sidecars.",
                    discovery_policy=capability_views.DISCOVERY_POLICY,
                    harness_policy=harness_policy.VERSION,
                ),
            )
        study = self.enterContext(ConfirmedCloseStudy(work, reopen=True))
        lead = study.next_actor("run")
        study.roots.delivery.attribution.start(lead.thread, lead.turn)
        pending = study.brief(lead).get("pi_method_scope", {}).get("status") == "pending"
        study.call(lead, "gx_query_catalog", {"kind": "all", **({"pi_method_scope": []} if pending else {})}, "cat-open")
        study.read_json_artifact(lead, source, "read-src-open")
        return work, study, run_id, source, lead

    def _setup_open_mean_harness(self):
        """Fresh open-ended study with ungrounded metric-bearing mean.json and controlled review hooks."""
        from gx_core.p0 import v62_sources

        _work, study, rid, src, lead = self._open_ended_study()
        db = study.conn

        def next_open_lead():
            actor = study.next_actor("run")
            study.roots.delivery.attribution.start(actor.thread, actor.turn)
            return actor

        def wake_open(note: str):
            v6_goal.record_observation(db, rid, src, source=note)
            study.advance()
            return next_open_lead()

        def stage_open(actor, key: str, body: dict):
            return study.call(actor, "gx_stage_claim", body, key)

        reviews_by_target: dict[str, list[dict]] = {}
        reviews_by_ref: dict[str, dict] = {}
        orig_claim_ground = v62_sources.claim_ground

        def fake_published_reviews(conn, run_id, scope, through, target):
            return [r for r in reviews_by_target.get(target, ()) if r["publication_event_id"] <= through]

        def fake_claim_ground(conn, run_id, ref, decision_scope, event_cursor, **kw):
            if ref in reviews_by_ref and reviews_by_ref[ref]["publication_event_id"] <= event_cursor:
                return dict(reviews_by_ref[ref])
            return orig_claim_ground(conn, run_id, ref, decision_scope, event_cursor, **kw)

        self.enterContext(patch.object(v62_sources, "published_reviews", side_effect=fake_published_reviews))
        self.enterContext(patch.object(v62_sources, "claim_ground", side_effect=fake_claim_ground))

        def add_review_open(*, claim_text: str, applicability: str, direction: str, target_claim_ref: str):
            rev_id = ids.new_id("review")
            ev_id = ids.new_id("evidence")
            with store.transaction(db, transaction_owner="test.d13", operation="review", run_id=rid):
                ev_seq = store.append_event(
                    db,
                    run_id=rid,
                    kind="v62.source.reviewed",
                    actor="independent-reviewer",
                    subject_kind="source_review",
                    subject_id=rev_id,
                    payload={"review_ref": rev_id, "target_claim_ref": target_claim_ref, "direction": direction},
                    evidence_level="EXECUTION_OBSERVED",
                )
            rec = {
                "ref": rev_id,
                "artifact_ref": rev_id,
                "review_ref": rev_id,
                "evidence_ref": ev_id,
                "source_ref": src,
                "source_class": "reviewed_source_evidence",
                "record_nature": "formal_evidence",
                "claim": claim_text,
                "applicability": applicability,
                "direction": direction,
                "verdict": "SUPPORTED",
                "target_claim_ref": target_claim_ref,
                "scope": "run",
                "event_id": ev_seq,
                "publication_event_id": ev_seq,
                "output_provenance": {"nature": "formal_evidence", "applicability_scopes": []},
            }
            reviews_by_target.setdefault(target_claim_ref, []).append(rec)
            reviews_by_ref[rev_id] = rec
            return rev_id

        br = dict(
            decision_branch("all"),
            hypothesis="Mean exceeds reference.",
            alternative="Mean is at or below reference.",
            method_family="Series",
            discriminating_observation="Mean of readings.",
            budget_limits=dict(job_submissions=1, cpu_seconds=60),
        )
        node = dict(
            op="add_node",
            branch="local:all",
            node="local:sample",
            capability=outputs_fixture.METHOD,
            inputs=[src],
            parameters={"selection": "all"},
            depends_on=[],
            question="Compute open-ended series mean.",
        )
        res = study.call(lead, "gx_decide_revision", {"decision": dict(mode="amend", evidence_refs=[src], ops=[br, node], rationale="Compute mean.")}, "open-mean")
        job = study.settle(res["aliases"]["local:sample"])
        study.advance()
        lead = next_open_lead()
        mean_ref = next(o["artifact_ref"] for o in manifest.read_manifest(db, job["job_id"])["completion"]["outputs"] if o["output_name"] == "mean.json")
        study.read_json_artifact(lead, mean_ref, "read-open-mean")
        base_open = dict(
            criteria="Independent observations under the same conditions.",
            limitations="No independent replication.",
            rationale="A transient drift would also fit.",
            evidence_refs=[mean_ref],
        )
        return study, db, rid, mean_ref, lead, base_open, wake_open, stage_open, add_review_open, reviews_by_ref

    def _run_anti_inheritance_mode(self, mode: str, stmt_v1: str, stmt_same: str, stmt_changed: str) -> None:
        study, db, rid, mean_ref, lead, base_open, wake_open, stage_open, add_review_open, reviews_by_ref = self._setup_open_mean_harness()
        scope_text = f"November 1-10, 2024 UTC ({mode}); zenith <= 80 degrees"
        # 1) Stage & adopt Rev 1 (exploratory limited_support on ungrounded metric-bearing analysis)
        v1_staged = stage_open(lead, f"d13-v1-{mode}", dict(base_open, level="limited_support", scope=scope_text, statement=stmt_v1))
        self.assertEqual(v1_staged.get("formal_grounding"), "ungrounded_exploratory")
        study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, v1_staged["claim_ref"]])}, f"adopt-v1-{mode}")
        rev1 = v6_claims.read_revision(db, rid, v1_staged["claim_ref"])
        self.assertEqual(rev1["publication"]["level"], "insufficient")
        self.assertNotEqual(rev1["statement"], stmt_v1)
        self.assertEqual(rev1["qualitative_notes"]["statement"], stmt_v1)

        # Attach an independent supporting review targeting Rev 1; reassess -> limited_support
        add_review_open(
            claim_text=rev1["statement"],
            applicability=scope_text,
            direction="supports",
            target_claim_ref=rev1["claim_revision_id"],
        )
        lead = wake_open(f"rev1-reviewed-{mode}")
        rev1_latest = json.loads(
            db.execute("SELECT document_json FROM hypothesis_revisions WHERE hypothesis_id=? ORDER BY revision DESC LIMIT 1", (rev1["hypothesis_id"],)).fetchone()[0]
        )
        self.assertEqual(rev1_latest["publication"]["level"], "limited_support")

        # Transparent spy on real v62_maturity.continuing_lineage across staging & adoption
        orig_cl = v62_maturity.continuing_lineage
        cl_calls: list[dict] = []

        def spy_continuing_lineage(proposed, prior, pins, method_pin):
            res = orig_cl(proposed, prior, pins, method_pin)
            cl_calls.append(
                {
                    "scope": proposed.get("scope"),
                    "statement": proposed.get("statement"),
                    "author_statement": (proposed.get("qualitative_notes") or {}).get("statement"),
                    "lineage": list(res),
                }
            )
            return res

        with patch.object(v62_maturity, "continuing_lineage", side_effect=spy_continuing_lineage):
            # 2) Changed explanation ("Time-of-day" -> "Cloud cover") with identical projected display statement:
            # Staging & adoption MUST pass identical args to continuing_lineage and both break review auto-inheritance!
            cl_calls.clear()
            changed_staged = stage_open(
                lead,
                f"d13-chg-{mode}",
                dict(base_open, level="limited_support", previous_claim_ref=rev1_latest["claim_revision_id"], scope=scope_text, statement=stmt_changed),
            )
            self.assertEqual(changed_staged["status"], "PROPOSED")
            self.assertEqual(changed_staged.get("formal_grounding"), "ungrounded_exploratory")
            self.assertEqual(len(cl_calls), 1)
            stage_chg_call = cl_calls[-1]
            study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, changed_staged["claim_ref"]])}, f"adopt-chg-{mode}")
            self.assertEqual(len(cl_calls), 2)
            attach_chg_call = cl_calls[-1]
            self.assertEqual(stage_chg_call, attach_chg_call)
            self.assertEqual(stage_chg_call["lineage"], [])
            self.assertEqual(stage_chg_call["author_statement"], stmt_changed)
            rev_chg = v6_claims.read_revision(db, rid, changed_staged["claim_ref"])
            self.assertEqual(rev_chg["hypothesis_id"], rev1["hypothesis_id"])
            self.assertEqual(rev_chg["previous_claim_ref"], rev1_latest["claim_revision_id"])
            self.assertEqual(rev_chg["publication"]["level"], "insufficient")
            self.assertEqual(rev_chg["publication"]["supporting_refs"], [])
            self.assertEqual(rev_chg["qualitative_notes"]["statement"], stmt_changed)
            lead = wake_open(f"after-chg-{mode}")

            # 3) Same original explanation & scope positive control -> staging & adoption pass identical args & BOTH inherit review!
            scope_same = f"November 1-10, 2024 UTC ({mode}-same); zenith <= 80 degrees"
            p1_staged = stage_open(lead, f"d13-p1-{mode}", dict(base_open, level="open", scope=scope_same, statement=stmt_v1))
            study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, p1_staged["claim_ref"]])}, f"adopt-p1-{mode}")
            p1 = v6_claims.read_revision(db, rid, p1_staged["claim_ref"])
            p1_review_ref = add_review_open(
                claim_text=p1["statement"],
                applicability=scope_same,
                direction="supports",
                target_claim_ref=p1["claim_revision_id"],
            )
            lead = wake_open(f"p1-reviewed-{mode}")
            p1_latest = json.loads(
                db.execute("SELECT document_json FROM hypothesis_revisions WHERE hypothesis_id=? ORDER BY revision DESC LIMIT 1", (p1["hypothesis_id"],)).fetchone()[0]
            )
            cl_calls.clear()
            p2_staged = stage_open(
                lead,
                f"d13-p2-{mode}",
                dict(base_open, level="limited_support", previous_claim_ref=p1_latest["claim_revision_id"], scope=scope_same, statement=stmt_same),
            )
            self.assertEqual(p2_staged["status"], "PROPOSED")
            self.assertEqual(len(cl_calls), 1)
            stage_same_call = cl_calls[-1]
            study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, p2_staged["claim_ref"]])}, f"adopt-p2-{mode}")
            self.assertEqual(len(cl_calls), 2)
            attach_same_call = cl_calls[-1]
            self.assertEqual(stage_same_call, attach_same_call)
            self.assertEqual(stage_same_call["lineage"], p1_latest["maturity_lineage"])
            self.assertGreater(len(stage_same_call["lineage"]), 0)
            p2 = v6_claims.read_revision(db, rid, p2_staged["claim_ref"])
            self.assertEqual(p2["publication"]["level"], "limited_support")
            self.assertIn(p1_review_ref, p2["publication"]["supporting_refs"])
            lead = wake_open(f"after-p2-{mode}")

            # 4) Changed scope negative control -> staging & adoption pass identical args & BOTH break lineage!
            cl_calls.clear()
            p3_staged = stage_open(
                lead,
                f"d13-scope-chg-{mode}",
                dict(base_open, level="limited_support", previous_claim_ref=p2["claim_revision_id"], scope=scope_same + " shifted", statement=stmt_same),
            )
            self.assertEqual(p3_staged.get("formal_grounding"), "ungrounded_exploratory")
            self.assertEqual(len(cl_calls), 1)
            stage_scope_call = cl_calls[-1]
            study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, p3_staged["claim_ref"]])}, f"adopt-p3-{mode}")
            self.assertEqual(len(cl_calls), 2)
            attach_scope_call = cl_calls[-1]
            self.assertEqual(stage_scope_call, attach_scope_call)
            self.assertEqual(stage_scope_call["lineage"], [])
            p3 = v6_claims.read_revision(db, rid, p3_staged["claim_ref"])
            self.assertEqual(p3["publication"]["level"], "insufficient")
            self.assertEqual(p3["publication"]["supporting_refs"], [])

    def test_06a_d1_3_anti_inheritance_no_metric_selected(self):
        self._run_anti_inheritance_mode(
            "no_metric_selected",
            "Time-of-day explains the observed shift.",
            "Time-of-day explains the observed shift.",
            "Cloud cover explains the observed shift.",
        )

    def test_06b_d1_3_anti_inheritance_metric_selected(self):
        self._run_anti_inheritance_mode(
            "metric_selected",
            "Time-of-day explains shift with reading {{metric:reading}}.",
            "Time-of-day explains shift with reading {{metric:reading}}.",
            "Cloud cover explains shift with reading {{metric:reading}}.",
        )

    def test_06c_d1_3_claude_bounded_reassess_on_counterevidence(self):
        study, db, rid, mean_ref, lead, base_open, _wake_open, stage_open, add_review_open, _reviews_by_ref = self._setup_open_mean_harness()
        re_scope = "November 1-10, 2024 UTC (reassess); zenith <= 80 degrees"
        re_staged = stage_open(
            lead,
            "d13-reassess-stage",
            dict(base_open, level="limited_support", scope=re_scope, statement="Clear-sky negative residual persists across stations."),
        )
        self.assertEqual(re_staged.get("formal_grounding"), "ungrounded_exploratory")
        study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[mean_ref, re_staged["claim_ref"]])}, "adopt-reassess")
        re_v1 = v6_claims.read_revision(db, rid, re_staged["claim_ref"])
        self.assertEqual(re_v1["publication"]["level"], "insufficient")
        self.assertEqual(re_v1["publication"]["proposed_level"], "limited_support")

        add_review_open(claim_text=re_v1["statement"], applicability=re_scope, direction="opposes", target_claim_ref=re_v1["claim_revision_id"])
        changes = v62_maturity.reassess(db, rid)
        self.assertTrue(changes)
        re_latest = json.loads(
            db.execute("SELECT document_json FROM hypothesis_revisions WHERE hypothesis_id=? ORDER BY revision DESC LIMIT 1", (re_v1["hypothesis_id"],)).fetchone()[0]
        )
        self.assertEqual(re_latest["publication"]["level"], "contested")
        self.assertEqual(re_latest["science"]["level"], "contested")
        self.assertEqual(re_latest["publication"]["proposed_level"], "limited_support")
        self.assertTrue(any("exceeds" in r for r in re_latest["publication"]["reasons"]))
        # Idempotent at same cursor
        self.assertEqual(v62_maturity.reassess(db, rid), [])

    def test_07_d1_4_export_fidelity_claims_result_json_and_evidence_lines(self):
        work, study, rid, src, lead = self._open_ended_study()
        db = study.conn

        br = dict(
            decision_branch("all"),
            hypothesis="Mean exceeds reference.",
            alternative="Mean is at or below reference.",
            method_family="Series",
            discriminating_observation="Mean of readings.",
            budget_limits=dict(job_submissions=1, cpu_seconds=60),
        )
        node = dict(
            op="add_node",
            branch="local:all",
            node="local:sample",
            capability=outputs_fixture.METHOD,
            inputs=[src],
            parameters={"selection": "all"},
            depends_on=[],
            question="Compute open-ended series mean for export.",
        )
        res = study.call(lead, "gx_decide_revision", {"decision": dict(mode="amend", evidence_refs=[src], ops=[br, node], rationale="Compute mean.")}, "d14-mean")
        job = study.settle(res["aliases"]["local:sample"])
        study.advance()
        lead = study.next_actor("run")
        study.roots.delivery.attribution.start(lead.thread, lead.turn)
        mean_ref = next(o["artifact_ref"] for o in manifest.read_manifest(db, job["job_id"])["completion"]["outputs"] if o["output_name"] == "mean.json")
        study.read_json_artifact(lead, mean_ref, "read-mean-d14")
        tr_ref = study.call(
            lead,
            "gx_python_transform",
            dict(
                inputs=[src],
                code="import json\nfrom pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({'ok': 1}))\n",
                output_filename="tr.json",
            ),
            "tr-d14",
        )["artifact_ref"]
        study.read_json_artifact(lead, tr_ref, "read-tr-d14")

        stmt_no_tag = "Clear-sky bias stems from instrument thermal offset."
        stmt_with_tag = "Thermal offset aligns with measured {{metric:reading}}."
        stmt_plain = "Unprojected plain exploratory statement."

        base_d14 = dict(
            criteria="Independent observations under the same conditions.",
            limitations="No independent replication.",
            rationale="A transient drift would also fit.",
        )
        s1 = study.call(
            lead,
            "gx_stage_claim",
            dict(base_d14, level="limited_support", scope="Nov 1-10, 2024; zenith <= 80 deg", statement=stmt_no_tag, evidence_refs=[tr_ref, mean_ref]),
            "d14-no-tag",
        )
        s2 = study.call(
            lead,
            "gx_stage_claim",
            dict(base_d14, level="limited_support", scope="Nov 1-10, 2024; zenith <= 80 deg (tag)", statement=stmt_with_tag, evidence_refs=[tr_ref, mean_ref]),
            "d14-with-tag",
        )
        s3 = study.call(
            lead,
            "gx_stage_claim",
            dict(base_d14, level="limited_support", scope="Nov 1-10, 2024; plain", statement=stmt_plain, evidence_refs=[tr_ref]),
            "d14-plain",
        )
        self.assertEqual(s1.get("formal_grounding"), "ungrounded_exploratory")
        self.assertEqual(s2.get("formal_grounding"), "ungrounded_exploratory")
        self.assertEqual(s3.get("formal_grounding"), "ungrounded_exploratory")

        close = study.call(
            lead,
            "gx_close_run",
            dict(
                conclusion="Closing exploratory study with preserved author interpretations.",
                evidence_refs=[src, tr_ref, mean_ref],
                claim_refs=[s1["claim_ref"], s2["claim_ref"], s3["claim_ref"]],
                stop_reason="SCIENTIFIC_COMPLETION",
                unresolved=[],
            ),
            "close-d14",
        )
        self.assertEqual(close["outcome"], "adopted")
        study.advance()

        ev_data = research_evidence.evidence(db, rid)
        by_scope = {c["scope"]: c for c in ev_data["exploratory_claims"]}
        c_no_tag = by_scope["Nov 1-10, 2024; zenith <= 80 deg"]
        c_with_tag = by_scope["Nov 1-10, 2024; zenith <= 80 deg (tag)"]
        c_plain = by_scope["Nov 1-10, 2024; plain"]

        self.assertEqual(c_no_tag["statement"], "No named measurement selected.")
        self.assertEqual(c_no_tag["author_statement"], {"status": "UNVERIFIED", "statement": stmt_no_tag})
        self.assertEqual(c_no_tag["level"], "insufficient")
        self.assertEqual(c_no_tag["classification"], "unregistered_interpretation")

        self.assertIn("reading =", c_with_tag["statement"])
        self.assertEqual(c_with_tag["author_statement"], {"status": "UNVERIFIED", "statement": stmt_with_tag})
        self.assertEqual(c_with_tag["level"], "insufficient")

        # When formal statement equals original statement, author_statement is omitted (zero bloat)
        self.assertEqual(c_plain["statement"], stmt_plain)
        self.assertNotIn("author_statement", c_plain)

        # Verify evidence_lines renders Author interpretation (UNVERIFIED)
        lines_text = "\n".join(research_evidence.evidence_lines(ev_data))
        self.assertIn(f"Author interpretation (UNVERIFIED): {stmt_no_tag}", lines_text)
        self.assertIn(f"Author interpretation (UNVERIFIED): {stmt_with_tag}", lines_text)

        # Verify full research_report result.json preserves author_statement inside exploratory_claims
        out_dir = work / "d14_report"
        exported = research_report.export(db, rid, out_dir, {"source": "test_d14"})
        res_doc = json.loads(Path(exported["result"]).read_text(encoding="utf-8"))
        res_by_scope = {c["scope"]: c for c in res_doc["exploratory_claims"]}
        self.assertEqual(res_by_scope["Nov 1-10, 2024; zenith <= 80 deg"]["author_statement"], {"status": "UNVERIFIED", "statement": stmt_no_tag})
        self.assertEqual(res_by_scope["Nov 1-10, 2024; zenith <= 80 deg (tag)"]["author_statement"], {"status": "UNVERIFIED", "statement": stmt_with_tag})
        self.assertNotIn("author_statement", res_by_scope["Nov 1-10, 2024; plain"])


if __name__ == "__main__":
    unittest.main()
