"""Step 20 (Phase 8 Track 8C) Permanent Menu Schema, Compaction & Claim Publication Regression Guard.

Co-level with contracts.contract_digest():
  1. Verifies zero contract_digest() drift and zero structural schema drift vs 03e2a5dc baseline.
  2. Guards compact UTF-8 inputSchema < 5,000 B for gx_query_catalog (Lead & Module) and gx_stage_claim (Lead),
     reporting exact headroom in failure messages (e.g., "26 B headroom" at 4,974 / 5,000 B).
  3. Verifies seat-rendered visibility on real OAuth Lead (scope='run', named_method_inputs=True) and Module
     (science_analysis) briefs, confirming Module exposes NO gx_stage_claim tool.
  4. Exercises the actual pinned codex-cli 0.177.3 binary (app-server against loopback 127.0.0.1 /v1/responses)
     with BOTH positive control (descriptions survive dynamic_tool.rs + compaction.rs onto the wire) AND
     negative control (an inflated >5,000 B wire schema triggers Rust strip_schema_descriptions).
  5. Verifies zero gate relaxation on v62_catalog.query limit [1..40] and v6_claims.set_publication
     positive/negative partial-vs-complete material coverage pair (plus live ResearchStudy claim_ground / claim_number).

Active arm mode defaults to GX_8C_EXPECTED_ARM env var (default "A1" or updated to exact kept arm when committed).
"""
from __future__ import annotations

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import contracts
from gx_core.errors import SchemaInvalid
from gx_core.hostobs import codex_pin
from gx_core.hostobs.app_server_client import AppServerClient
from gx_core.p0 import harness_policy, roots, v6_claims, v6_native, v62_catalog, v62_native, v621_policy
from gx_core.resource_profile import child_resource_environment

LOCKED_CONTRACT_COMBINED_SHA256 = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
CODEX_COMPACTION_BUDGET_BYTES = 5_000
LIMIT_HINT = "Page size 1-40 (default 15)."
CLAIM_BASE_DESC = (
    "Cite originals and new analysis (derived work alone cannot establish formal support). "
    "Exploratory values in rationale/tables, rules in criteria. Revise via previous_claim_ref; "
    "adopt via decision.evidence_refs+claim_ref or close with claim_refs+evidence_refs."
)
CLAIM_A2_SUFFIX = (
    " Use {{metric:metric_id}} for measured values. Cite eligible evidence_refs. "
    "Match level to direction, scope and coverage. Partial evidence may be insufficient."
)

# Default expected arm for committed regression check; overridable via GX_8C_EXPECTED_ARM during 3-arm offline gating.
COMMITTED_ARM = "A1"


def _expected_arm() -> str:
    return os.environ.get("GX_8C_EXPECTED_ARM", COMMITTED_ARM).strip().upper()


def _compact_utf8_bytes(obj: object) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _strip_descriptions(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: _strip_descriptions(v) for k, v in obj.items() if k != "description"}
    if isinstance(obj, list):
        return [_strip_descriptions(x) for x in obj]
    return obj


def _realistic_oauth_lead_brief() -> dict:
    return {
        "scope": "run",
        "harness_policy": harness_policy.VERSION,
        "evidence_policy": v621_policy.VERSION,
        "research_evidence_version": "6.2",
        "working_plan_policy": "gx.working_plan/1",
        "catalog_policy": "gx.catalog/1",
        "catalog_discovery": True,
        "research_effort": "medium",
        "module_catalog_available": True,
        "ad_hoc_delegation": True,
        "explicit_module_calls": True,
        "pi_method_scope": {"policy": "gx.working_plan/1"},
        "pi_quantity_scope": True,
        "module_templates": ["data_inventory@1", "hypothesis_space@1", "discriminating_experiment@1"],
        "source_tools": list(v62_native.SOURCE_TOOLS),
    }


def _realistic_module_brief() -> dict:
    return {
        "scope": "module:module_step20_regression",
        "harness_policy": harness_policy.VERSION,
        "evidence_policy": v621_policy.VERSION,
        "research_evidence_version": "6.2",
        "catalog_policy": "gx.catalog/1",
        "catalog_discovery": True,
        "allowed_tools": ["gx_task_context", "gx_query_catalog", "gx_read_artifact", "gx_python_transform"],
        "module": {"module_id": "module_step20_regression", "depth": 1, "module_role": "science_analysis"},
    }


def _make_publication_claim(*, measured_digests: list[str]) -> dict:
    """Build an in-memory assessed claim with 2 registered materials A & B, direction='supported'."""
    reg_a = {"artifact_ref": "gxa_mat_a", "sha256": "a" * 64}
    reg_b = {"artifact_ref": "gxa_mat_b", "sha256": "b" * 64}
    results = [
        {
            "artifact_ref": f"gxa_meas_{idx}",
            "supports": True,
            "matched_data_sha256": [digest],
        }
        for idx, digest in enumerate(measured_digests, start=1)
    ]
    return {
        "claim_revision_id": "clm_rev_test_1",
        "scope": "registered materials A and B",
        "rationale": "Observed positive directional measurement.",
        "assessment_cursor": 10,
        "science": {"claim_revision_id": "clm_rev_test_1"},
        "maturity": {
            "stage": "tested",
            "direction": "supported",
            "supporting_refs": [r["artifact_ref"] for r in results],
            "opposing_refs": [],
            "results": results,
            "gaps": [],
            "reasons": ["Assessed formal measurement supports direction."],
            "registration": {
                "event_id": 1,
                "quantifier": "all",
                "proposition_sha256": "c" * 64,
                "data": [reg_a, reg_b],
            },
        },
    }


class Step20Phase8Track8CMenuSchemaTests(unittest.TestCase):
    def test_01_contract_digest_and_zero_structural_drift(self):
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            LOCKED_CONTRACT_COMBINED_SHA256,
            "gx-h/contracts/mcp_tools.json MUST NOT drift under Track 8C!",
        )
        lead_brief = _realistic_oauth_lead_brief()
        mod_brief = _realistic_module_brief()
        for label, brief in (("lead", lead_brief), ("module", mod_brief)):
            q_spec = v62_native.query_tool(brief)
            base_q = deepcopy(contracts.native_goal_tool_spec(v62_native.QUERY))
            # limit must keep exact original structural contract (integer, minimum=1, NO maximum!)
            self.assertEqual(
                _strip_descriptions(q_spec["inputSchema"]["properties"]["limit"]),
                _strip_descriptions(base_q["inputSchema"]["properties"]["limit"]),
                f"{label} query_tool limit structural contract drifted",
            )
            self.assertNotIn("maximum", q_spec["inputSchema"]["properties"]["limit"])

    def test_02_compaction_budget_5000b_headroom_and_seat_visibility(self):
        arm = _expected_arm()
        lead_brief = _realistic_oauth_lead_brief()
        mod_brief = _realistic_module_brief()

        self.assertEqual(lead_brief.get("scope"), "run")
        self.assertTrue(harness_policy.named_method_inputs(lead_brief))

        lead_specs = v6_native.tool_specs(roots.WORKER_TOOLS, lead_brief)
        mod_specs = v6_native.tool_specs(roots.WORKER_TOOLS, mod_brief)

        lead_by_name = {t["name"]: t for t in lead_specs}
        mod_by_name = {t["name"]: t for t in mod_specs}

        self.assertIn("gx_query_catalog", lead_by_name)
        self.assertIn("gx_stage_claim", lead_by_name)
        self.assertIn("gx_query_catalog", mod_by_name)
        # Module seats MUST NOT expose gx_stage_claim
        self.assertNotIn("gx_stage_claim", mod_by_name)

        lead_q = lead_by_name["gx_query_catalog"]
        mod_q = mod_by_name["gx_query_catalog"]
        lead_c = lead_by_name["gx_stage_claim"]

        lead_q_bytes = _compact_utf8_bytes(lead_q["inputSchema"])
        mod_q_bytes = _compact_utf8_bytes(mod_q["inputSchema"])
        lead_c_bytes = _compact_utf8_bytes(lead_c["inputSchema"])

        lead_q_headroom = CODEX_COMPACTION_BUDGET_BYTES - lead_q_bytes
        mod_q_headroom = CODEX_COMPACTION_BUDGET_BYTES - mod_q_bytes
        lead_c_headroom = CODEX_COMPACTION_BUDGET_BYTES - lead_c_bytes

        self.assertLess(
            lead_q_bytes,
            CODEX_COMPACTION_BUDGET_BYTES,
            f"Early-warning Python pre-sanitization guard: Lead gx_query_catalog inputSchema={lead_q_bytes} B "
            f"exceeded 5,000 B ({lead_q_headroom} B headroom). Note: wire parameters in test_03 (4,634 B, "
            f"366 B headroom) is authoritative; re-verify test_03 if Python guard trips first.",
        )
        self.assertLess(
            mod_q_bytes,
            CODEX_COMPACTION_BUDGET_BYTES,
            f"Early-warning Python pre-sanitization guard: Module gx_query_catalog inputSchema={mod_q_bytes} B "
            f"exceeded 5,000 B ({mod_q_headroom} B headroom; wire test_03 is authoritative).",
        )
        self.assertLess(
            lead_c_bytes,
            CODEX_COMPACTION_BUDGET_BYTES,
            f"Early-warning Python pre-sanitization guard: Lead gx_stage_claim inputSchema={lead_c_bytes} B "
            f"exceeded 5,000 B ({lead_c_headroom} B headroom; wire test_03 is authoritative).",
        )

        # Exact expected bytes & seat-rendered descriptions per active arm
        self.assertEqual(lead_c_bytes, 4660, f"Lead gx_stage_claim inputSchema must stay 4,660 B (340 B headroom), got {lead_c_bytes}")
        if arm == "A0":
            self.assertEqual(lead_q_bytes, 4929)
            self.assertEqual(mod_q_bytes, 1762)
            self.assertNotIn("description", lead_q["inputSchema"]["properties"]["limit"])
            self.assertNotIn("description", mod_q["inputSchema"]["properties"]["limit"])
            self.assertEqual(lead_c["description"], CLAIM_BASE_DESC)
        elif arm == "A1":
            self.assertLessEqual(lead_q_bytes, 4974, f"Expected <=4,974 B (>=26 B headroom), got {lead_q_bytes}")
            self.assertEqual(mod_q_bytes, 1807, f"Expected 1,807 B (3,193 B headroom), got {mod_q_bytes}")
            self.assertEqual(lead_q["inputSchema"]["properties"]["limit"].get("description"), LIMIT_HINT)
            self.assertEqual(mod_q["inputSchema"]["properties"]["limit"].get("description"), LIMIT_HINT)
            self.assertEqual(lead_c["description"], CLAIM_BASE_DESC)
        elif arm == "A2":
            self.assertLessEqual(lead_q_bytes, 4974, f"Expected <=4,974 B (>=26 B headroom), got {lead_q_bytes}")
            self.assertEqual(mod_q_bytes, 1807, f"Expected 1,807 B (3,193 B headroom), got {mod_q_bytes}")
            self.assertEqual(lead_q["inputSchema"]["properties"]["limit"].get("description"), LIMIT_HINT)
            self.assertEqual(mod_q["inputSchema"]["properties"]["limit"].get("description"), LIMIT_HINT)
            self.assertEqual(lead_c["description"], CLAIM_BASE_DESC + CLAIM_A2_SUFFIX)
            self.assertEqual(len(lead_c["description"].encode("utf-8")), 417)
        else:
            self.fail(f"Unknown GX_8C_EXPECTED_ARM={arm!r}")

        # Verify critical Step 13 semantic cues survive intact
        self.assertIn("{{material_scope}}", lead_c["inputSchema"]["properties"]["scope"]["description"])
        for cue in ("previous_claim_ref", "decision.evidence_refs", "claim_refs"):
            self.assertIn(cue, lead_c["description"])
        for cue in ("delivery_completed", "report_received", "output_ref"):
            self.assertIn(cue, lead_c["inputSchema"]["properties"]["evidence_check"]["description"])

    def test_03_pinned_codex_binary_live_wire_compaction_positive_and_negative_control(self):
        """Exercise GX's ACTUAL bundled codex-cli 0.177.3 binary (SHA-256 verified against codex_pin.BINARY_SHA256)
        against loopback 127.0.0.1 /v1/responses to prove post-dynamic_tool.rs + post-compaction.rs wire preservation
        AND active compaction cliff."""
        repo_root = Path(contracts.__file__).resolve().parents[2]
        bundled = repo_root / "vendor" / "codex-runtime" / "package" / codex_pin.BINARY_MEMBER
        # Fail loudly if bundled Codex runtime is absent so wire compaction guard can never silently skip in CI!
        self.assertTrue(
            bundled.is_file(),
            f"Bundled pinned Codex App Server binary missing at {bundled}; wire compaction guard MUST NOT silently skip.",
        )
        self.assertEqual(
            hashlib.sha256(bundled.read_bytes()).hexdigest(),
            codex_pin.BINARY_SHA256,
            f"Bundled Codex binary SHA-256 mismatch at {bundled}",
        )
        codex_bin = str(bundled)

        arm = _expected_arm()
        lead_specs = v6_native.tool_specs(roots.WORKER_TOOLS, _realistic_oauth_lead_brief())
        q_spec = deepcopy(next(t for t in lead_specs if t["name"] == "gx_query_catalog"))
        c_spec = deepcopy(next(t for t in lead_specs if t["name"] == "gx_stage_claim"))

        # Negative control: intentionally exceed 5,000 B AFTER Rust sanitization to verify compaction fires!
        q_over = deepcopy(q_spec)
        q_over["name"] = "gx_query_catalog_overbudget_negctrl"
        q_over["inputSchema"]["properties"]["limit"]["description"] = "Overbudget probe " + ("X" * 1200)

        captured: list[dict] = []
        got_req = threading.Event()

        class CaptureHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                captured.append(json.loads(raw.decode("utf-8")))
                got_req.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                ev = {
                    "type": "response.completed",
                    "response": {"id": "resp_probe", "status": "completed", "output": [], "usage": {"input_tokens": 1, "output_tokens": 1}},
                }
                self.wfile.write(f"event: response.completed\ndata: {json.dumps(ev)}\n\n".encode("utf-8"))
                self.wfile.flush()

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory(prefix="gx-8c-wire-") as tmp:
            folder = Path(tmp)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_port}"
            (folder / "config.toml").write_text(
                f'model_provider="loopback"\n'
                f'chatgpt_base_url="{base}"\n'
                f'openai_base_url="{base}/v1"\n'
                f'check_for_update_on_startup=false\n'
                f'[model_providers.loopback]\n'
                f'name="Local wire compaction test"\n'
                f'base_url="{base}/v1"\n'
                f'wire_api="responses"\n'
                f'request_max_retries=0\n'
                f'stream_max_retries=0\n'
                f'[features]\napps=false\nplugins=false\nhooks=false\n'
                f'[analytics]\nenabled=false\n',
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k.lower().endswith("_proxy") or k in ("PATH", "LANG")}
            env.update(child_resource_environment())
            env.update(CODEX_HOME=tmp, HOME=tmp, NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
            client = AppServerClient(
                argv=[codex_bin, "-c", 'experimental_thread_store={type="local"}', "app-server", "--listen", "stdio://"],
                cwd=tmp,
                env=env,
                default_timeout=15,
            )
            try:
                with client:
                    client.request(
                        "initialize",
                        {"clientInfo": {"name": "gx", "version": "2"}, "capabilities": {"experimentalApi": True}},
                    )
                    client.notify("initialized", {})
                    tid = client.request(
                        "thread/start",
                        {
                            "cwd": tmp,
                            "model": "gpt-5.4",
                            "approvalPolicy": "never",
                            "sandbox": "read-only",
                            "dynamicTools": [q_spec, c_spec, q_over],
                        },
                    )["thread"]["id"]
                    client.request("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "ping"}]})
                    self.assertTrue(got_req.wait(10), "Pinned codex app-server did not POST to loopback /v1/responses")
            finally:
                srv.shutdown()
                srv.server_close()

        wire_tools = {t.get("name"): t for t in captured[0].get("tools", []) if isinstance(t, dict)}
        wq = wire_tools["gx_query_catalog"]
        wc = wire_tools["gx_stage_claim"]
        wo = wire_tools["gx_query_catalog_overbudget_negctrl"]

        # Positive control: descriptions survived Rust dynamic_tool.rs + compaction.rs onto the wire!
        wq_wire_bytes = _compact_utf8_bytes(wq["parameters"])
        self.assertLess(wq_wire_bytes, CODEX_COMPACTION_BUDGET_BYTES, f"Wire gx_query_catalog={wq_wire_bytes} B")
        self.assertIn("description", wq["parameters"]["properties"]["view"])
        if arm in ("A1", "A2"):
            self.assertEqual(wq["parameters"]["properties"]["limit"].get("description"), LIMIT_HINT)
        else:
            self.assertIsNone(wq["parameters"]["properties"]["limit"].get("description"))

        self.assertIn("{{material_scope}}", wc["parameters"]["properties"]["scope"].get("description", ""))
        if arm == "A2":
            self.assertEqual(wc["description"], CLAIM_BASE_DESC + CLAIM_A2_SUFFIX)
        else:
            self.assertEqual(wc["description"], CLAIM_BASE_DESC)

        # Negative control: overbudget schema ACTUALLY had descriptions stripped by Rust compaction.rs!
        self.assertIsNone(
            wo["parameters"]["properties"]["limit"].get("description"),
            "Expected Rust compaction.rs to strip limit.description when schema exceeds 5,000 B!",
        )
        self.assertNotIn("description", wo["parameters"]["properties"].get("view", {}))

    def test_04_zero_gate_relaxation_catalog_limit_and_claim_publication_pair(self):
        # 1. Codex positive/negative pair on v6_claims.set_publication (A only vs A+B)
        claim_partial = _make_publication_claim(measured_digests=["a" * 64])
        v6_claims.set_publication(claim_partial, proposed_level="limited_support", proposal_ref="gxa_prop_1")
        pub_partial = claim_partial["publication"]
        self.assertEqual(pub_partial["admissible_levels"], ["open", "insufficient"])
        self.assertEqual(pub_partial["level"], "insufficient")
        self.assertEqual(pub_partial["proposed_level"], "limited_support")
        self.assertEqual(pub_partial["unmeasured_data_refs"], ["gxa_mat_b"])

        claim_full = _make_publication_claim(measured_digests=["a" * 64, "b" * 64])
        v6_claims.set_publication(claim_full, proposed_level="limited_support", proposal_ref="gxa_prop_2")
        pub_full = claim_full["publication"]
        self.assertEqual(pub_full["admissible_levels"], ["open", "insufficient", "limited_support"])
        self.assertEqual(pub_full["level"], "limited_support")
        self.assertEqual(pub_full["proposed_level"], "limited_support")
        self.assertEqual(pub_full["unmeasured_data_refs"], [])

        # 2. Live ResearchStudy checks: v62_catalog.query limit [1..40] & gx_stage_claim ground/number gates unchanged
        with tempfile.TemporaryDirectory(prefix="gx-8c-gates-") as td:
            with ResearchStudy(Path(td) / "ws", spec_updates={"research_effort": "medium"}) as s:
                brief = s.brief(s.lead)
                # Verify real ResearchStudy Lead brief has scope='run' and named_method_inputs=True
                self.assertEqual(brief.get("scope"), "run")
                self.assertTrue(harness_policy.named_method_inputs(brief))
                live_specs = v6_native.tool_specs(roots.WORKER_TOOLS, brief, conn=s.conn, run_id=s.run_id)
                live_by_name = {t["name"]: t for t in live_specs}
                arm = _expected_arm()
                if arm in ("A1", "A2"):
                    self.assertEqual(live_by_name["gx_query_catalog"]["inputSchema"]["properties"]["limit"].get("description"), LIMIT_HINT)
                if arm == "A2":
                    self.assertIn(CLAIM_A2_SUFFIX, live_by_name["gx_stage_claim"]["description"])

                # Catalog limit boundary checks: omitted (15), 1, 40 succeed; >40 clamps cleanly to 40 (Phase 17); <=0 fails with exact SchemaInvalid
                for good_args in (
                    {"kind": "all", "query": "coverage"},
                    {"kind": "all", "query": "coverage", "limit": 1},
                    {"kind": "all", "query": "coverage", "limit": 40},
                ):
                    res = v62_catalog.query(s.conn, s.run_id, brief, good_args)
                    self.assertIsInstance(res, dict)
                clamped = v62_catalog.query(s.conn, s.run_id, brief, {"kind": "all", "query": "coverage", "limit": 41})
                self.assertEqual(clamped.get("limit"), 40)
                self.assertEqual(clamped.get("limit_clamped_from"), 41)
                for bad_limit in (0, -1):
                    with self.assertRaisesRegex(SchemaInvalid, "between 1 and 40"):
                        v62_catalog.query(s.conn, s.run_id, brief, {"kind": "all", "query": "coverage", "limit": bad_limit})

                # Claim staging gate checks: domain numbers in scope round-trip cleanly; ungrounded raw input directional -> claim_ground
                mat_ref = brief["materials"][0]["artifact_ref"]
                res_num_scope = s.call(s.lead, "gx_stage_claim", {
                    "statement": "Coverage exceeds baseline.",
                    "level": "open",
                    "scope": "stations with zenith <= 80 degrees",
                    "criteria": "Formal coverage audit on daytime observations.",
                    "rationale": "Preserving exact zenith boundary in scope.",
                    "limitations": "Pending formal analysis.",
                    "evidence_refs": [mat_ref],
                }, "clm-num-scope")
                self.assertEqual(res_num_scope.get("status"), "PROPOSED")
                staged_doc = json.loads(
                    s.conn.execute(
                        "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.claim.staged' AND subject_id=?",
                        (s.run_id, res_num_scope["claim_ref"]),
                    ).fetchone()[0]
                )
                self.assertEqual(staged_doc["claim"]["scope"], "stations with zenith <= 80 degrees")

                with self.assertRaises(SchemaInvalid) as cm_gnd:
                    s.call(s.lead, "gx_stage_claim", {
                        "statement": "Input file confirms treatment works.",
                        "level": "limited_support",
                        "scope": "all study samples",
                        "criteria": "Formal measurement comparison.",
                        "rationale": "Attempting directional claim on raw input only.",
                        "limitations": "No formal analysis run.",
                        "evidence_refs": [mat_ref],
                    }, "clm-bad-gnd")
                self.assertEqual(getattr(getattr(cm_gnd.exception, "claim_correction", None), "reason", None), "claim_ground")

                # Valid open claim on raw input succeeds
                res_ok = s.call(s.lead, "gx_stage_claim", {
                    "statement": "Input dataset requires formal coverage verification.",
                    "level": "open",
                    "scope": "all supplied study records",
                    "criteria": "Formal coverage job over daytime records.",
                    "rationale": "Initial hypothesis prior to formal evaluation.",
                    "limitations": "Pending formal analysis.",
                    "evidence_refs": [mat_ref],
                }, "clm-ok-open")
                self.assertEqual(res_ok.get("status"), "PROPOSED")


if __name__ == "__main__":
    unittest.main()
