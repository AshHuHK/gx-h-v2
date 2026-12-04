"""Unit and integration tests for dual-pool CODEX_HOME routing, Mode-A seats, Pinned Handoff Header, 3-state handoffs, and multi-provider VERIFIED attribution."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.hostobs import host_policy
from gx_core.persistence import store
from gx_core.p0 import (
    metering,
    pools,
    profiles,
    research_routes,
    schema as p0_schema,
    seat_routing,
    v62_lead,
    v62_modules,
    v6_goal,
)


class DualPoolAndModeATests(unittest.TestCase):
    def test_kimi_pool_home_materialization_is_secret_free_and_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            env = {
                "KIMI_API_KEY": "sk-super-secret-do-not-persist-1234567890",
                "GX_KIMI_BASE_URL": "https://api.kimi.com/coding/v1",
                "CODEX_HOME": str(Path(tmp) / "oauth_home"),
            }
            home = pools.ensure_pool_home(pools.KIMI_POOL, state_dir=state, environ=env)
            self.assertEqual(home, (state / "codex_home_kimi").resolve())
            cfg_text = (home / "config.toml").read_text(encoding="utf-8")
            models_doc = json.loads((home / "models.json").read_text(encoding="utf-8"))
            self.assertNotIn("sk-super-secret", cfg_text)
            self.assertIn('wire_api = "responses"', cfg_text)
            self.assertIn("requires_openai_auth = false", cfg_text)
            self.assertIn('web_search = "disabled"', cfg_text)
            self.assertIn('env_key = "KIMI_API_KEY"', cfg_text)
            self.assertIn('base_url = "https://api.kimi.com/coding/v1"', cfg_text)
            self.assertIn('model = "k3.1-pro"', cfg_text)
            slugs = {m["slug"] for m in models_doc["models"]}
            self.assertTrue({"k3.1-pro", "kimi-k3.1-pro", "k3", "kimi-k3"}.issubset(slugs))
            for entry in models_doc["models"]:
                self.assertIn("model_messages", entry)
                self.assertEqual(entry.get("multi_agent_version"), "v1")
                self.assertIs(entry.get("supports_parallel_tool_calls"), True)
            # OAuth home was never created or modified
            self.assertFalse((Path(tmp) / "oauth_home").exists())

    def test_effort_mapping_and_model_canonicalization(self):
        self.assertEqual(pools.map_effort_for_provider("kimi", "ultra"), "high")
        self.assertEqual(pools.map_effort_for_provider("kimi", "xhigh"), "high")
        self.assertEqual(pools.map_effort_for_provider("kimi", "max"), "max")
        self.assertEqual(pools.map_effort_for_provider("kimi", "low"), "low")
        self.assertEqual(pools.map_effort_for_provider("openai", "ultra"), "ultra")
        self.assertEqual(pools.map_effort_for_provider("openai", "xhigh"), "xhigh")

        coding_env = {"KIMI_API_KEY": "k", "KIMI_API_BASE": "https://api.kimi.com/coding/v1"}
        cn_env = {"MOONSHOT_API_KEY": "m", "GX_KIMI_BASE_URL": "https://api.moonshot.cn/v1"}
        self.assertEqual(pools.normalize_kimi_model("kimi-k3.1-pro", environ=coding_env), "k3.1-pro")
        self.assertEqual(pools.normalize_kimi_model("k3.1-pro", environ=cn_env), "kimi-k3.1-pro")

    def test_mode_a_seat_classification_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            env = {
                **os.environ,
                "KIMI_API_KEY": "sk-test-key-00000000000000000000",
                "GX_KIMI_BASE_URL": "https://api.kimi.com/coding/v1",
            }
            with patch.dict(os.environ, env, clear=True):
                with profiles.selection_scope(brain_mode="mode-a", state_dir=state):
                    doc, digest, host = host_policy.p0_host()
                    self.assertEqual(doc["p0_brain_mode"], "mode-a")
                    self.assertEqual(host["policy_selection"]["brain_mode"], "mode-a")
                    run_row = {
                        "run_id": "gxr_test_mode_a",
                        "agent_policy_json": ids.canonical_json(doc),
                        "agent_policy_sha256": digest,
                        "host_json": ids.canonical_json(host),
                    }
                    lead_seat = pools.resolve_seat_spec(run_row, scope="run")
                    self.assertEqual(lead_seat["pool_id"], "kimi")
                    self.assertEqual(lead_seat["model_provider"], "kimi")
                    self.assertEqual(lead_seat["seat_category"], "run_lead")

                    lit_seat = pools.resolve_seat_spec(
                        run_row,
                        scope="module:mod_lit",
                        module_id="offline_literature_mechanism",
                        tools=["gx_read_source", "gx_submit_module_report"],
                    )
                    self.assertEqual(lit_seat["pool_id"], "oauth")
                    self.assertEqual(lit_seat["model_provider"], "openai")
                    self.assertEqual(lit_seat["model"], "gpt-6.2-astra")
                    self.assertEqual(lit_seat["reasoning_effort"], "max")
                    self.assertEqual(lit_seat["seat_category"], "science_analysis")

                    audit_seat = pools.resolve_seat_spec(
                        run_row,
                        scope="module:mod_audit",
                        module_id="evidence_audit",
                        tools=["gx_review_evidence", "gx_submit_module_report"],
                    )
                    self.assertEqual(audit_seat["pool_id"], "oauth")
                    self.assertEqual(audit_seat["seat_category"], "evidence_audit")

                    design_seat = pools.resolve_seat_spec(
                        run_row,
                        scope="module:mod_design",
                        module_id="ad_hoc",
                        capabilities=["macrocycle-boltzgen-generate@1"],
                        capability_cards=[{"method": {"family": "macrocycle_backbone_generation"}, "cost_class": "gpu"}],
                        tools=["gx_decide_revision", "gx_submit_module_report"],
                    )
                    self.assertEqual(design_seat["pool_id"], "kimi")
                    self.assertEqual(design_seat["model_provider"], "kimi")
                    self.assertEqual(design_seat["seat_category"], "compute_design")

    def test_persisted_seat_pinned_header_truncation_and_3state_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                self.assertTrue(seat_routing.roots_has_pool_columns(conn))
                env = {
                    **os.environ,
                    "KIMI_API_KEY": "sk-test-key-00000000000000000000",
                    "GX_KIMI_BASE_URL": "https://api.kimi.com/coding/v1",
                }
                with patch.dict(os.environ, env, clear=True):
                    with profiles.selection_scope(brain_mode="mode-a", state_dir=Path(tmp)):
                        doc, digest, host = host_policy.p0_host()

                with store.transaction(conn) as tx:
                    rid = "gxr_test_continuity_01"
                    tx.execute(
                        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                        "VALUES('gxb_run_1',NULL,?,'{\"tokens\":1000000,\"api_calls\":50}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,agent_policy_json,agent_policy_sha256,created_at,updated_at) "
                        "VALUES(?,'proj','Design cyclic peptide','ACTIVE','gxb_run_1','{\"inputs\":{},\"files\":[]}',?,?,?,'2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid, ids.canonical_json(host), ids.canonical_json(doc), digest),
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
                        "VALUES(?,'Design cyclic peptide',1,'{}','[]','{}')",
                        (rid,),
                    )
                    # Verify persist_brief persists ResolvedSeatSpec atomically without planner hardcoding
                    mod_seat = seat_routing.resolve_and_persist_scope_seat(
                        tx,
                        rid,
                        "module:mod_lit_01",
                        module_id="offline_literature_mechanism",
                        tools=["gx_read_source", "gx_submit_module_report"],
                    )
                    brief = {"run_id": rid, "scope": "module:mod_lit_01", "goal": "Design cyclic peptide", "evidence_refs": []}
                    tid = v6_goal.persist_brief(
                        tx, rid, "module:mod_lit_01", brief, None, 1, "evt_key_1", 1, "gxb_run_1", seat_spec=mod_seat
                    )
                    saved_task_seat = seat_routing.load_task_seat(tx, tid)
                    task_row = tx.execute("SELECT role, input_json FROM tasks WHERE task_id=?", (tid,)).fetchone()
                    self.assertEqual(saved_task_seat["pool_id"], "oauth")
                    self.assertEqual(saved_task_seat["model_provider"], "openai")
                    self.assertEqual(saved_task_seat["seat_category"], "science_analysis")
                    self.assertEqual(task_row["role"], "researcher")
                    self.assertEqual(json.loads(task_row["input_json"])["seat_spec"]["pool_id"], "oauth")

                    # Test 3-state report handoff persistence: REPORT_DELIVERED -> LEAD_READ -> LEAD_ADOPTED
                    tx.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,media_type,namespace,rel_path,sha256,bytes,created_at,provenance_json) "
                        "VALUES('gxa_rep_1',?,'module_report_bundle','application/json','r','rep.json','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',10,'2026-11-29T00:00:00Z','{}')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,media_type,namespace,rel_path,sha256,bytes,created_at,provenance_json) "
                        "VALUES('gxa_dec_1',?,'v6_decision','application/json','r','dec.json','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',10,'2026-11-29T00:00:00Z','{}')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                        "VALUES('mod_lit_01',?,'module:mod_lit_01','br_1','offline_literature_mechanism','1',1,1,'lit','spec','COMPLETE',?,?,'ok1','sha','{}','{}','gxb_run_1','{}','{}','[]')",
                        (rid, tid, tx.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (tid,)).fetchone()[0]),
                    )
                    mod_row = tx.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_lit_01'").fetchone()
                    seat_routing.record_report_delivered(
                        tx, rid, mod_row, "gxa_rep_1", published_event_id=10, wake_event_id=11, author_kind="MODULE"
                    )
                    h1 = seat_routing.report_handoffs(tx, rid)
                    self.assertEqual(h1[0]["handoff_state"], "REPORT_DELIVERED")
                    seat_routing.record_lead_read(tx, rid, ["gxa_rep_1"], task_id=tid, thread_id="thr_lead", turn_id="trn_1")
                    h2 = seat_routing.report_handoffs(tx, rid)
                    self.assertEqual(h2[0]["handoff_state"], "LEAD_READ")
                    seat_routing.record_lead_adopted(tx, rid, ["gxa_rep_1"], decision_ref="gxa_dec_1", event_id=20)
                    h3 = seat_routing.report_handoffs(tx, rid)
                    self.assertEqual(h3[0]["handoff_state"], "LEAD_ADOPTED")
                    self.assertEqual(
                        [t["state"] for t in h3[0]["transitions"]],
                        ["REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED"],
                    )

                # Test 64 KB brief truncation preserves pinned_handoff_header and pinned_evidence_refs
                big_brief = {
                    "run_id": rid,
                    "scope": "run",
                    "goal": "Design macrocycle binder avoiding catalytic triad S160/D206/H237",
                    "goal_version": 1,
                    "head": None,
                    "research_effort": "deep",
                    "trigger": {"since_cursor": 0, "through_cursor": 25, "changes": []},
                    "budget": {"limits": {}, "spent": {}, "reserved": {}, "available": {}},
                    "materials": [],
                    "capabilities": [],
                    "branches": [],
                    "nodes": [],
                    "claims": [],
                    "observations": [],
                    "evidence_refs": ["gxa_rep_1"],
                    "pi_dialogue": [{"text": "X" * 3000, "id": f"m{i}"} for i in range(30)],
                    "pinned_handoff_header": {
                        "goal_version": 1,
                        "goal_excerpt": "Design macrocycle binder avoiding catalytic triad S160/D206/H237",
                        "quantitative_commitments": [{"label": "min_candidates", "count": 2}],
                        "active_hypotheses": [{"id": "hyp_1", "text": "Target distal groove away from S160/D206/H237"}],
                        "high_water_topics": [{"topic": "residue_offset", "text": "27-aa signal peptide offset"}],
                        "signed_module_handoffs": [
                            {
                                "module_instance_id": "mod_lit_01",
                                "report_ref": "gxa_rep_1",
                                "handoff_state": "LEAD_ADOPTED",
                                "pool_id": "oauth",
                                "structured_constraints": {
                                    "forbidden_residues": ["A:160", "A:206", "A:237"],
                                    "residue_offset": 27,
                                },
                            }
                        ],
                        "pinned_evidence_refs": ["gxa_rep_1"],
                    },
                }
                _, delivery = v62_lead.deliver(conn, big_brief, 16384)
                self.assertLessEqual(len(ids.canonical_json(delivery).encode("utf-8")), 16384)
                self.assertIn("pinned_handoff_header", delivery)
                self.assertEqual(delivery["pinned_handoff_header"]["goal_version"], 1)
                self.assertIn("gxa_rep_1", delivery["evidence_refs"])
                self.assertTrue(delivery["pinned_handoff_header"]["signed_module_handoffs"])
            finally:
                conn.close()

    def test_multi_provider_verified_turn_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                rollout = Path(tmp) / "codex_home_kimi" / "sessions" / "rollout-2026-thr_kimi_1.jsonl"
                rollout.parent.mkdir(parents=True)
                lines = [
                    {"type": "session_meta", "payload": {"id": "thr_kimi_1", "session_id": "thr_kimi_1", "model_provider": "kimi"}},
                    {"type": "event_msg", "timestamp": "2026-11-29T00:00:01Z", "payload": {"type": "turn_started", "turn_id": "turn_k1"}},
                    {"type": "turn_context", "timestamp": "2026-11-29T00:00:01Z", "payload": {"turn_id": "turn_k1", "model": "k3.1-pro"}},
                    {"type": "token_usage_record", "timestamp": "2026-11-29T00:00:02Z", "payload": {"turn_id": "turn_k1", "thread_id": "thr_kimi_1", "response_id": "resp_k1"}},
                    {"type": "event_msg", "timestamp": "2026-11-29T00:00:03Z", "payload": {"type": "turn_complete", "turn_id": "turn_k1"}},
                ]
                rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                with store.transaction(conn) as tx:
                    tx.execute(
                        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                        "VALUES('gxb_r2',NULL,'gxr_k2','{}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')"
                    )
                    tx.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,created_at,updated_at) "
                        "VALUES('gxr_k2','p','o','ACTIVE','gxb_r2','{}','{\"policy_selection\":{\"test_mode\":false,\"model_provider\":\"kimi\"}}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')"
                    )
                    tx.execute(
                        "INSERT INTO p0_roots(root_key,run_id,cwd,role,model,effort,brief,state,thread_id,provider,effective_profile_json,pool_id,seat_category) "
                        "VALUES('rk1','gxr_k2','/tmp/x','planner','k3.1-pro','high','brief','bound','thr_kimi_1','kimi','{\"provider\":\"kimi\",\"model\":\"k3.1-pro\",\"effort\":\"high\"}','kimi','run_lead')"
                    )
                    tx.execute(
                        "INSERT INTO p0_usage_host_histories(thread_id,run_id,root_id,path) VALUES('thr_kimi_1','gxr_k2','thr_kimi_1',?)",
                        (str(rollout),),
                    )
                    tx.execute(
                        "INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status) VALUES('thr_kimi_1','turn_k1','completed')"
                    )
                root_row = conn.execute("SELECT * FROM p0_roots WHERE thread_id='thr_kimi_1'").fetchone()
                turns = research_routes._turns(conn, "gxr_k2", Path(tmp), root_row, selection={"test_mode": False})
                self.assertEqual(len(turns), 1)
                self.assertEqual(turns[0]["classification"], "NATIVE_MODEL")
                self.assertEqual(turns[0]["verification"], "VERIFIED (provider=kimi)")
                self.assertEqual(turns[0]["pool_id"], "kimi")
                self.assertEqual(turns[0]["seat_category"], "run_lead")

                # Verify loopback provider still classifies as SCRIPTED
                turns_loop = research_routes._turns(
                    conn,
                    "gxr_k2",
                    Path(tmp),
                    {**dict(root_row), "provider": "gx_loopback"},
                    selection={"test_mode": True, "test_endpoints": {"gx_loopback": "http://127.0.0.1:9999"}},
                )
                self.assertEqual(turns_loop[0]["classification"], "SCRIPTED")
            finally:
                conn.close()

    def test_kimi_dynamic_tool_schema_normalization(self):
        tools = [
            {
                "name": "gx_submit_product",
                "inputSchema": {
                    "type": "object",
                    "properties": {"product": {"type": "object"}},
                    "required": ["product"],
                    "additionalProperties": False,
                },
            },
            {
                "type": "namespace",
                "name": "gx",
                "tools": [
                    {
                        "name": "gx_decide_revision",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "ops": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {"parameters": {"type": "object"}},
                                        "additionalProperties": False,
                                    },
                                }
                            },
                            "additionalProperties": False,
                        },
                    }
                ],
            },
        ]
        # OAuth pool is untouched (identity)
        oauth_tools = pools.normalize_dynamic_tools_for_pool(tools, pools.OAUTH_POOL)
        self.assertIs(oauth_tools, tools)
        self.assertNotIn("additionalProperties", oauth_tools[0]["inputSchema"]["properties"]["product"])

        # Kimi pool explicitly marks open objects as additionalProperties=True while keeping closed schemas closed
        kimi_tools = pools.normalize_dynamic_tools_for_pool(tools, pools.KIMI_POOL)
        self.assertIsNot(kimi_tools, tools)
        self.assertIs(kimi_tools[0]["inputSchema"]["additionalProperties"], False)
        self.assertIs(kimi_tools[0]["inputSchema"]["properties"]["product"]["additionalProperties"], True)
        nested = kimi_tools[1]["tools"][0]["inputSchema"]["properties"]["ops"]["items"]["properties"]["parameters"]
        self.assertIs(nested["additionalProperties"], True)
        # Original input was not mutated
        self.assertNotIn("additionalProperties", tools[0]["inputSchema"]["properties"]["product"])

    def test_oauth_pool_isolates_from_global_npm_codex_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake_home"
            fake_home.mkdir()
            with patch.object(Path, "home", return_value=fake_home):
                default_oauth = pools.pool_home(pools.OAUTH_POOL, environ={})
                self.assertEqual(default_oauth, fake_home / ".codex-gx")
                self.assertNotEqual(default_oauth, fake_home / ".codex")
                env_out = pools.pool_env(pools.OAUTH_POOL, {})
                self.assertEqual(env_out["CODEX_HOME"], str(fake_home / ".codex-gx"))
                self.assertTrue((fake_home / ".codex-gx").is_dir())
                # Explicit CODEX_HOME is honored (e.g. test harnesses)
                explicit = str(Path(tmp) / "explicit_home")
                self.assertEqual(
                    pools.pool_home(pools.OAUTH_POOL, environ={"CODEX_HOME": explicit}),
                    Path(explicit),
                )
                # Dedicated GX_P0_OAUTH_CODEX_HOME takes top precedence over CODEX_HOME
                dedicated = str(Path(tmp) / "dedicated_gx_oauth")
                self.assertEqual(
                    pools.pool_home(
                        pools.OAUTH_POOL,
                        environ={"CODEX_HOME": explicit, "GX_P0_OAUTH_CODEX_HOME": dedicated},
                    ),
                    Path(dedicated),
                )

    def test_deposited_qc_and_target_prep_mode_a_seat_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            env = {
                **os.environ,
                "KIMI_API_KEY": "sk-test-key-00000000000000000000",
                "GX_KIMI_BASE_URL": "https://api.kimi.com/coding/v1",
            }
            with patch.dict(os.environ, env, clear=True):
                with profiles.selection_scope(brain_mode="mode-a", state_dir=state):
                    doc, digest, host = host_policy.p0_host()
                    self.assertNotIn(
                        "target_structure_preparation",
                        doc["p0_seat_classification"]["compute_design_tags"],
                    )
                    run_row = {
                        "run_id": "gxr_test_mode_a_caps",
                        "agent_policy_json": ids.canonical_json(doc),
                        "agent_policy_sha256": digest,
                        "host_json": ids.canonical_json(host),
                    }

                    # 1) deposited-macrocycle-qc@1 stays on oauth (science_analysis), NEVER kimi
                    for mod_id, req_cat in (
                        ("structure_qc_review", None),
                        ("data_inventory", None),
                        ("ad_hoc", "science_analysis"),
                        ("ad_hoc", None),
                    ):
                        qc_seat = pools.resolve_seat_spec(
                            run_row,
                            scope=f"module:mod_qc_{mod_id}_{req_cat}",
                            module_id=mod_id,
                            capabilities=["deposited-macrocycle-qc@1"],
                            capability_cards=[
                                {
                                    "capability_version": "deposited-macrocycle-qc@1",
                                    "family": "macrocycle_design",
                                    "tags": ["macrocycle_design"],
                                    "cost_class": "cpu",
                                }
                            ],
                            tools=["gx_decide_revision", "gx_submit_module_report"],
                            requested_seat_category=req_cat,
                        )
                        self.assertEqual(qc_seat["pool_id"], "oauth")
                        self.assertEqual(qc_seat["model_provider"], "openai")
                        self.assertEqual(qc_seat["seat_category"], "science_analysis")

                    # 2a) macrocycle-target-prep@1 on science_analysis modules / seat stays on oauth
                    prep_card = {
                        "capability_version": "macrocycle-target-prep@1",
                        "family": "target_structure_preparation",
                        "tags": ["macrocycle_design", "target_structure_preparation"],
                        "cost_class": "cpu",
                    }
                    for mod_id, req_cat in (
                        ("structure_qc_review", None),
                        ("data_inventory", None),
                        ("offline_literature_mechanism", None),
                        ("ad_hoc", "science_analysis"),
                    ):
                        prep_oauth = pools.resolve_seat_spec(
                            run_row,
                            scope=f"module:mod_prep_{mod_id}_{req_cat}",
                            module_id=mod_id,
                            capabilities=["macrocycle-target-prep@1"],
                            capability_cards=[prep_card],
                            tools=["gx_decide_revision", "gx_submit_module_report"],
                            requested_seat_category=req_cat,
                        )
                        self.assertEqual(prep_oauth["pool_id"], "oauth")
                        self.assertEqual(prep_oauth["model_provider"], "openai")
                        self.assertEqual(prep_oauth["seat_category"], "science_analysis")

                    # 2b) macrocycle-target-prep@1 on molecular_design, compute_design seat,
                    #     or alongside generative/stage1/cofold capabilities routes to kimi
                    prep_mol_design = pools.resolve_seat_spec(
                        run_row,
                        scope="module:mod_prep_mol_design",
                        module_id="molecular_design",
                        capabilities=["macrocycle-target-prep@1"],
                        capability_cards=[prep_card],
                        tools=["gx_decide_revision", "gx_submit_module_report"],
                    )
                    self.assertEqual(prep_mol_design["pool_id"], "kimi")
                    self.assertEqual(prep_mol_design["seat_category"], "compute_design")

                    prep_explicit_compute = pools.resolve_seat_spec(
                        run_row,
                        scope="module:mod_prep_explicit_compute",
                        module_id="ad_hoc",
                        capabilities=["macrocycle-target-prep@1"],
                        capability_cards=[prep_card],
                        tools=["gx_decide_revision", "gx_submit_module_report"],
                        requested_seat_category="compute_design",
                    )
                    self.assertEqual(prep_explicit_compute["pool_id"], "kimi")
                    self.assertEqual(prep_explicit_compute["seat_category"], "compute_design")

                    for gen_cap in (
                        "macrocycle-boltzgen-generate@1",
                        "rfd4-binder-design@1",
                        "mpnn-sequence-design@1",
                        "bindcraft-binder-campaign@1",
                        "macrocycle-stage1-filter@1",
                        "macrocycle-boltz2-cofold-eval@1",
                    ):
                        combo_seat = pools.resolve_seat_spec(
                            run_row,
                            scope=f"module:mod_combo_{gen_cap}",
                            module_id="structure_qc_review",
                            capabilities=["macrocycle-target-prep@1", gen_cap],
                            capability_cards=[prep_card],
                            tools=["gx_decide_revision", "gx_submit_module_report"],
                            requested_seat_category="science_analysis",
                        )
                        self.assertEqual(combo_seat["pool_id"], "oauth")
                        self.assertNotEqual(combo_seat["model_provider"], "kimi")
                        self.assertEqual(combo_seat["seat_category"], "science_analysis")

    def test_downstream_module_pinned_header_artifact_lineage_and_holdout_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                assets = ArtifactService(conn)
                rid = "gxr_test_lineage_01"

                def _write_json_artifact(tx_conn, artifact_ref: str, kind: str, rel_path: str, doc: dict) -> str:
                    raw_bytes = ids.canonical_json(doc).encode("utf-8")
                    sha = hashlib.sha256(raw_bytes).hexdigest()
                    target = assets.resolve_path(rid, rel_path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(raw_bytes)
                    tx_conn.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,media_type,namespace,rel_path,sha256,bytes,created_at,provenance_json) "
                        "VALUES(?,?,?,'application/json',?,?,?,?,?,?)",
                        (artifact_ref, rid, kind, rid, rel_path, sha, len(raw_bytes), "2026-11-29T00:00:00Z", "{}"),
                    )
                    return sha

                with store.transaction(conn) as tx:
                    tx.execute(
                        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                        "VALUES('gxb_lin_1',NULL,?,'{}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,created_at,updated_at) "
                        "VALUES(?,'proj','Design distal cyclic peptide','ACTIVE','gxb_lin_1','{\"inputs\":{\"discovery_policy\":\"gx.catalog/1\"},\"files\":[]}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
                        "VALUES(?,'Design distal cyclic peptide',1,'{}','[]','{}')",
                        (rid,),
                    )
                    lead_seat = seat_routing.persist_scope_seat(
                        tx,
                        rid,
                        "run",
                        {
                            "pool_id": "kimi",
                            "model_provider": "kimi",
                            "model": "k3.1-pro",
                            "reasoning_effort": "high",
                            "seat_category": "run_lead",
                            "role": "planner",
                            "multi_agent": False,
                        },
                    )
                    lead_tid = v6_goal.persist_brief(
                        tx,
                        rid,
                        "run",
                        {
                            "run_id": rid,
                            "scope": "run",
                            "goal": "Design distal cyclic peptide",
                            "evidence_refs": [],
                        },
                        None,
                        1,
                        "evt_key_lead_1",
                        1,
                        "gxb_lin_1",
                        seat_spec=lead_seat,
                    )
                    lead_ctx_ref = tx.execute(
                        "SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead_tid,)
                    ).fetchone()[0]

                    spec_doc = {
                        "schema": "gx.macrocycle.target_spec.1",
                        "hotspot_residues": ["A:88", "A:92", "A:115"],
                        "forbidden_residues": ["A:160", "A:206", "A:237"],
                        "numbering": {"signal_peptide_offset": 27, "chain": "A"},
                        "design_constraints": {"chemistry": "head_to_tail_amide"},
                    }
                    spec_sha = _write_json_artifact(
                        tx, "gxa_target_spec_1", "target_spec", "target-spec.json", spec_doc
                    )
                    secret_sha = _write_json_artifact(
                        tx,
                        "gxa_ungranted_secret",
                        "analysis",
                        "ungranted-notes.json",
                        {"note": "must never leak into downstream pinned_evidence_refs or artifact_shas"},
                    )

                    rep_bundle = {
                        "schema": "gx.v62.module_report_bundle.1",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "Prepared TargetSpec with 27-aa signal-peptide offset; avoid catalytic triad S160/D206/H237.",
                                "source_refs": ["gxa_target_spec_1"],
                            }
                        ],
                        "sources": [
                            {"artifact_ref": "gxa_target_spec_1", "sha256": spec_sha, "kind": "target_spec"},
                            {"artifact_ref": "gxa_ungranted_secret", "sha256": secret_sha, "kind": "analysis"},
                        ],
                        "artifact_refs": ["gxa_target_spec_1"],
                        "gaps": [],
                        "next_steps": [],
                    }
                    _write_json_artifact(tx, "gxa_rep_1", "module_report_bundle", "rep-oauth-prep.json", rep_bundle)

                    seat_routing.persist_scope_seat(
                        tx,
                        rid,
                        "module:mod_prep_01",
                        {
                            "pool_id": "oauth",
                            "model_provider": "openai",
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "max",
                            "seat_category": "science_analysis",
                            "role": "researcher",
                            "multi_agent": False,
                        },
                    )
                    tx.execute(
                        "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                        "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                        "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                        "VALUES('mod_prep_01',?,'module:mod_prep_01','br_prep','structure_qc_review','1',1,1,"
                        "'prep','TargetSpec','COMPLETE',?,?,'ok_prep','sha_prep','{}','{}','gxb_lin_1','{}','{}','[]')",
                        (rid, lead_tid, lead_ctx_ref),
                    )
                    receipt = {
                        "module_instance_id": "mod_prep_01",
                        "report_ref": "gxa_rep_1",
                        "source_refs": ["gxa_target_spec_1", "gxa_ungranted_secret"],
                    }
                    tx.execute(
                        "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,request_sha256,receipt_json) "
                        "VALUES('mod_prep_01',?,'gxa_rep_1','op_rep_1','rsha_1',?)",
                        (rid, ids.canonical_json(receipt)),
                    )
                    prep_row = tx.execute(
                        "SELECT * FROM v62_modules WHERE module_instance_id='mod_prep_01'"
                    ).fetchone()
                    seat_routing.record_report_delivered(
                        tx,
                        rid,
                        prep_row,
                        "gxa_rep_1",
                        published_event_id=5,
                        wake_event_id=6,
                        author_kind="MODULE",
                        report_status="COMPLETE",
                    )
                    seat_routing.record_lead_adopted(
                        tx, rid, ["gxa_target_spec_1"], decision_ref="gxa_dec_lead", event_id=7
                    )

                downstream_brief = {
                    "run_id": rid,
                    "scope": "module:mod_design_01",
                    "goal": "Design distal cyclic peptide",
                    "goal_version": 1,
                    "materials": [
                        {"artifact_ref": "gxa_target_spec_1", "role": "target_spec", "name": "target-spec.json"}
                    ],
                    "claims": [],
                    "evidence_refs": ["gxa_target_spec_1"],
                }
                extra_ctx = {
                    "research_intents": [
                        {
                            "intent": "route_distal_groove",
                            "binding_state": "BOUND_EXECUTABLE",
                            "question": "Generate head-to-tail macrocycles targeting A:88/A:92/A:115 without occluding S160/D206/H237.",
                        }
                    ],
                    "research_topic_findings": [
                        {
                            "topic": "numbering_crosswalk",
                            "interpretation": "UniProt to author numbering shifts by -27 residues.",
                            "event_id": 8,
                            "source_refs": ["gxa_target_spec_1", "gxa_ungranted_secret"],
                        }
                    ],
                }
                header = seat_routing.build_pinned_handoff_header(
                    conn,
                    rid,
                    "module:mod_design_01",
                    downstream_brief,
                    extra_context=extra_ctx,
                )

                self.assertEqual(len(header["signed_module_handoffs"]), 1)
                handoff_entry = header["signed_module_handoffs"][0]
                self.assertEqual(handoff_entry["module_instance_id"], "mod_prep_01")
                self.assertEqual(handoff_entry["pool_id"], "oauth")
                self.assertEqual(handoff_entry["handoff_state"], "LEAD_ADOPTED")
                self.assertIn("27-aa signal-peptide offset", handoff_entry["finding_excerpt"])

                constraints = handoff_entry["structured_constraints"]
                self.assertEqual(constraints["target_spec_ref"], "gxa_target_spec_1")
                self.assertEqual(constraints["hotspot_residues"], ["A:88", "A:92", "A:115"])
                self.assertEqual(constraints["forbidden_residues"], ["A:160", "A:206", "A:237"])
                self.assertEqual(constraints["numbering"], {"signal_peptide_offset": 27, "chain": "A"})
                self.assertEqual(constraints["residue_offset"], 27)
                self.assertEqual(constraints["closure_type"], "head_to_tail_amide")
                self.assertEqual(constraints["artifact_shas"], {"gxa_target_spec_1": spec_sha})
                self.assertNotIn("gxa_ungranted_secret", constraints["artifact_shas"])

                # Holdout safety: gxa_target_spec_1 is pinned, while ungranted gxa_rep_1 & gxa_ungranted_secret are NOT
                self.assertIn("gxa_target_spec_1", header["pinned_evidence_refs"])
                self.assertNotIn("gxa_rep_1", header["pinned_evidence_refs"])
                self.assertNotIn("gxa_ungranted_secret", header["pinned_evidence_refs"])

                # Extra context merged cleanly without mutating downstream_brief keys
                self.assertNotIn("research_intents", downstream_brief)
                self.assertNotIn("research_topic_findings", downstream_brief)
                self.assertEqual(header["active_hypotheses"][0]["id"], "route_distal_groove")
                self.assertEqual(header["high_water_topics"][0]["topic"], "numbering_crosswalk")
                self.assertIn("-27 residues", header["high_water_topics"][0]["excerpt"])
                self.assertEqual(header["high_water_topics"][0]["source_refs"], ["gxa_target_spec_1"])

                # Also verify v62_modules._brief end-to-end preserves materials schema (strips 'publication')
                # while propagating upstream_report_refs into pinned_handoff_header
                with store.transaction(conn) as tx:
                    design_grant = {
                        "input_refs": ["gxa_target_spec_1"],
                        "capabilities": [],
                        "tools": ["gx_decide_revision", "gx_submit_module_report"],
                    }
                    design_snapshot = {
                        "module_id": "molecular_design",
                        "module_version": "1",
                        "materials": [
                            {
                                "artifact_ref": "gxa_target_spec_1",
                                "sha256": spec_sha,
                                "name": "target-spec.json",
                                "role": "target_spec",
                                "publication": {"report_ref": "gxa_rep_1"},
                            }
                        ],
                        "capabilities": [],
                        "goal": "Design distal cyclic peptide",
                        "intent": {"objective": "Design distal cyclic peptide"},
                        "instructions": "Generate cyclic peptides from TargetSpec.",
                    }
                    tx.execute(
                        "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                        "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                        "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                        "VALUES('mod_design_01',?,'module:mod_design_01','br_design','molecular_design','1',1,2,"
                        "'design','CandidateCohort','OPEN',?,?,'ok_design','sha_design','{}',?,'gxb_lin_1','{}',?,'[]')",
                        (rid, lead_tid, lead_ctx_ref, ids.canonical_json(design_grant), ids.canonical_json(design_snapshot)),
                    )
                design_row = conn.execute(
                    "SELECT * FROM v62_modules WHERE module_instance_id='mod_design_01'"
                ).fetchone()
                full_mod_brief = v62_modules._brief(conn, design_row, [], ())
                self.assertEqual(len(full_mod_brief["materials"]), 1)
                self.assertNotIn("publication", full_mod_brief["materials"][0])
                self.assertEqual(full_mod_brief["evidence_refs"], ["gxa_target_spec_1"])
                mod_hdr = full_mod_brief["pinned_handoff_header"]
                self.assertEqual(len(mod_hdr["signed_module_handoffs"]), 1)
                self.assertEqual(mod_hdr["signed_module_handoffs"][0]["pool_id"], "oauth")
                self.assertEqual(
                    mod_hdr["signed_module_handoffs"][0]["structured_constraints"]["target_spec_ref"],
                    "gxa_target_spec_1",
                )
                self.assertIn("gxa_target_spec_1", mod_hdr["pinned_evidence_refs"])
                self.assertNotIn("gxa_rep_1", mod_hdr["pinned_evidence_refs"])
            finally:
                conn.close()

    def test_large_target_spec_overrides_empty_draft_and_branch_hypotheses_pin(self):
        """Regression test: >32 KB TargetSpec (e.g. 387 forbidden residues) overrides empty draft and v6_branches populate active_hypotheses."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                rid = "gxr_large_ts_01"

                def _put_json(tx, ref, kind, rel_name, doc):
                    raw = ids.canonical_json(doc).encode("utf-8")
                    out_p = tmp_path / "artifacts" / "files" / rel_name
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_bytes(raw)
                    sha = hashlib.sha256(raw).hexdigest()
                    tx.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,media_type,namespace,rel_path,sha256,bytes,created_at,provenance_json) "
                        "VALUES(?,?,?,'application/json','files',?,?,?,'2026-11-29T00:00:00Z','{}')",
                        (ref, rid, kind, rel_name, sha, len(raw)),
                    )
                    return sha, len(raw)

                with store.transaction(conn) as tx:
                    tx.execute(
                        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                        "VALUES('gxb_lg_1',NULL,?,'{}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,created_at,updated_at) "
                        "VALUES(?,'proj','Design TL1A trimer cyclic peptide','ACTIVE','gxb_lg_1','{\"inputs\":{\"discovery_policy\":\"gx.catalog/1\"},\"files\":[]}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
                        "VALUES(?,'Design TL1A trimer cyclic peptide',1,'{}','[]','{}')",
                        (rid,),
                    )
                    lead_seat = seat_routing.persist_scope_seat(
                        tx,
                        rid,
                        "run",
                        {
                            "pool_id": "kimi",
                            "model_provider": "kimi",
                            "model": "k3.1-pro",
                            "reasoning_effort": "high",
                            "seat_category": "run_lead",
                            "role": "planner",
                            "multi_agent": True,
                        },
                    )
                    lead_tid = v6_goal.persist_brief(
                        tx,
                        rid,
                        "run",
                        {"run_id": rid, "scope": "run", "goal": "Design TL1A trimer cyclic peptide", "evidence_refs": []},
                        None,
                        1,
                        "evt_lg_lead",
                        1,
                        "gxb_lg_1",
                        seat_spec=lead_seat,
                    )
                    lead_ctx = tx.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead_tid,)).fetchone()[0]

                    draft_spec = {
                        "schema": "gx.target_spec/1",
                        "hotspot_residues": [{"chain": "A", "number": 37, "expected_residue": "GLN"}],
                        "forbidden_residues": [],
                    }
                    draft_sha, draft_len = _put_json(tx, "gxa_ts_draft", "gx_target_spec", "draft/target-spec.json", draft_spec)
                    self.assertLess(draft_len, 4096)

                    # Final 50+ KB TargetSpec with 387 forbidden residues (mimicking 2RE9 homotrimer)
                    final_spec = {
                        "schema": "gx.target_spec/1",
                        "hotspot_residues": [
                            {"chain": "A", "number": n, "expected_residue": "ALA"} for n in (34, 35, 36, 37)
                        ],
                        "forbidden_residues": [
                            {"chain": "A" if i < 130 else ("B" if i < 260 else "C"), "number": i + 1, "expected_residue": "GLY", "scheme": "author"}
                            for i in range(387)
                        ],
                        "forbidden_clearance_angstrom": 4.0,
                        "numbering": [{"chain": "A", "offset": 0, "residue_count": 164, "notes": "X" * 100} for _ in range(80)],
                        "design_constraints": {"chemistry": "head_to_tail_amide", "excluded_amino_acids": "C"},
                    }
                    final_sha, final_len = _put_json(tx, "gxa_ts_final", "gx_target_spec", "final/target-spec.json", final_spec)
                    self.assertGreater(final_len, 32768)

                    rep_bundle = {
                        "schema": "gx.v62.module_report_bundle.1",
                        "status": "COMPLETE",
                        "findings": [{"text": "Adopted intact 2RE9 A/B/C trimer TargetSpec with 387 forbidden residues.", "source_refs": ["gxa_ts_final"]}],
                        "sources": [
                            {"artifact_ref": "gxa_ts_draft", "sha256": draft_sha, "kind": "gx_target_spec"},
                            {"artifact_ref": "gxa_ts_final", "sha256": final_sha, "kind": "gx_target_spec"},
                        ],
                        "artifact_refs": ["gxa_ts_draft", "gxa_ts_final"],
                    }
                    _put_json(tx, "gxa_rep_lg", "module_report_bundle", "rep-lg.json", rep_bundle)
                    seat_routing.persist_scope_seat(
                        tx,
                        rid,
                        "module:mod_prep_lg",
                        {
                            "pool_id": "oauth",
                            "model_provider": "openai",
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "max",
                            "seat_category": "science_analysis",
                            "role": "researcher",
                            "multi_agent": False,
                        },
                    )
                    tx.execute(
                        "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                        "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                        "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                        "VALUES('mod_prep_lg',?,'module:mod_prep_lg','br_lg','structure_qc_review','1',1,1,"
                        "'prep','TargetSpec','COMPLETE',?,?,'ok_lg','sha_lg','{}','{}','gxb_lg_1','{}','{}','[]')",
                        (rid, lead_tid, lead_ctx),
                    )
                    tx.execute(
                        "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,request_sha256,receipt_json) "
                        "VALUES('mod_prep_lg',?,'gxa_rep_lg','op_lg','rsha_lg',?)",
                        (rid, ids.canonical_json({"module_instance_id": "mod_prep_lg", "report_ref": "gxa_rep_lg", "source_refs": ["gxa_ts_draft", "gxa_ts_final"]})),
                    )
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES('br_hyp_1',?,'gxa_rep_lg',?,'OPEN')",
                        (rid, ids.canonical_json({"branch": "br_hyp_1", "hypothesis": "12-14 aa head-to-tail macrocycles bind TL1A chain-A A34-A37 while maintaining >=4.0 A clearance from 387 forbidden residues."})),
                    )

                brief = {
                    "run_id": rid,
                    "scope": "module:mod_design_lg",
                    "goal": "Design TL1A trimer cyclic peptide",
                    "goal_version": 1,
                    "branches": [{"branch_id": "br_hyp_1", "status": "OPEN", "hypothesis": "12-14 aa head-to-tail macrocycles bind TL1A chain-A A34-A37 while maintaining >=4.0 A clearance from 387 forbidden residues."}],
                    "materials": [{"artifact_ref": "gxa_ts_final", "role": "gx_target_spec", "name": "target-spec.json"}],
                    "evidence_refs": ["gxa_ts_draft", "gxa_ts_final"],
                }
                header = seat_routing.build_pinned_handoff_header(conn, rid, "module:mod_design_lg", brief)
                self.assertEqual(len(header["signed_module_handoffs"]), 1)
                c = header["signed_module_handoffs"][0]["structured_constraints"]
                self.assertEqual(c["target_spec_ref"], "gxa_ts_final")
                self.assertEqual(c["forbidden_residues_count"], 387)
                self.assertEqual(c["hotspot_residues_count"], 4)
                self.assertEqual(c["forbidden_clearance_angstrom"], 4.0)
                self.assertTrue(c["forbidden_residues"])
                self.assertEqual(c["artifact_shas"].get("gxa_ts_final"), final_sha)
                self.assertEqual(len(header["active_hypotheses"]), 1)
                self.assertEqual(header["active_hypotheses"][0]["id"], "br_hyp_1")
                self.assertIn("387 forbidden residues", header["active_hypotheses"][0]["excerpt"])
            finally:
                conn.close()

    def test_kimi_v1_collab_agent_tool_call_meters_native_child(self):
        """Regression test: Codex multi_agent_v1 CollabAgentToolCall (spawnAgent) registers child in p0_native_child_meters."""
        from types import SimpleNamespace
        from gx_core.p0.root_delivery import RootDelivery

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                rid = "gxr_kimi_v1_child"
                with store.transaction(conn) as tx:
                    tx.execute(
                        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                        "VALUES('gxb_kv1',NULL,?,'{\"tokens\":100000,\"api_calls\":10}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,created_at,updated_at) "
                        "VALUES(?,'proj','Kimi child test','ACTIVE','gxb_kv1','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
                        (rid,),
                    )
                    tx.execute(
                        "INSERT INTO p0_roots(root_key,run_id,cwd,role,model,effort,brief,state,thread_id,provider,pool_id,seat_category) "
                        "VALUES('rk_kv1',?,'/tmp/k','planner','k3.1-pro','high','brief','bound','thr_parent_k','kimi','kimi','run_lead')",
                        (rid,),
                    )
                fake_roots = SimpleNamespace(
                    conn=conn,
                    run_id=rid,
                    _binding=lambda tid: {"thread_id": tid} if tid == "thr_parent_k" else None,
                    _request=lambda *a, **k: {},
                )
                delivery = RootDelivery(fake_roots)
                delivery.observe_descendant(
                    "item/completed",
                    {
                        "threadId": "thr_parent_k",
                        "turnId": "turn_parent_1",
                        "item": {
                            "type": "collabAgentToolCall",
                            "id": "multi_agent_v1--_--spawn_agent_0_abc",
                            "tool": "spawnAgent",
                            "status": "completed",
                            "senderThreadId": "thr_parent_k",
                            "receiverThreadIds": ["thr_child_k1"],
                        },
                    },
                )
                row = conn.execute(
                    "SELECT * FROM p0_native_child_meters WHERE run_id=? AND child_id='thr_child_k1'",
                    (rid,),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["root_id"], "thr_parent_k")
                self.assertEqual(row["parent_id"], "thr_parent_k")
                self.assertEqual(row["owner_turn"], "turn_parent_1")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
