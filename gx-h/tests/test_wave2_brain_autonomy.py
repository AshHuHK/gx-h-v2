"""Wave 2.5 control-plane autonomy tests (Behaviors 1-4 + negative controls).

Exercises the official decision (v6_native / v6_decisions), transform (gx_python_transform),
and JobService / budgets entry points — without hardcoding domain logic into generic rules.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from acceptance.v622.test_close import SurveyedStudy
from acceptance.v62a.interleavings_fixture import draft
from gx_core import budgets, config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, manifest as cap_manifest, msa_inputs, registry, shipped
from gx_core.errors import BudgetExceeded, HoldActive, ResourceDenied, SchemaInvalid, ScopeDenied
from gx_core.jobs.service import JobService
from gx_core.orchestration import service as orch_service
from gx_core.p0 import (
    atomic_select,
    budget_pool,
    capability_summary,
    capability_views,
    catalog_index,
    conversation,
    driver as p0_driver,
    fault_triage,
    harness_policy,
    intent,
    manifest as p0_manifest,
    metering,
    module_guidance,
    module_methods,
    pi_method_scope,
    prerequisites,
    python_transform,
    recipe_holdout,
    research_dialogue,
    roots as p0_roots,
    seat_routing,
    v6_claims,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_native,
    v6_recipes,
    v62_budget,
    v62_lead,
    v62_modules,
    v62_native,
    v62_outputs,
    v62_sources,
    v624_operations,
)
from gx_core.plugins import goal as goal_plugins, loader as plugin_loader
from gx_core.hostobs.app_server_client import AppServerResponseError, ReceivedMessage
from gx_core.persistence import store
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
MATERIALS_DIR = ROOT / "examples" / "ispetase-immobilization" / "materials"
REAL_6EQE_CIF = MATERIALS_DIR / "6EQE.cif"
REAL_UNIPROT_TXT = MATERIALS_DIR / "A0A0K8P6T7.txt"

SYNTHETIC_SINGLE_CHAIN_CIF = """\
data_TEST1
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
ATOM 7 LEU A 7 9.0 0.0 0.0
ATOM 8 ILE A 8 10.5 0.0 0.0
#
"""

SYNTHETIC_MULTICHAIN_CIF = """\
data_MULTI
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
ATOM 7 TRP B 1 20.0 0.0 0.0
ATOM 8 TYR B 2 21.5 0.0 0.0
ATOM 9 PHE B 3 23.0 0.0 0.0
ATOM 10 HIS B 4 24.5 0.0 0.0
ATOM 11 LYS B 5 26.0 0.0 0.0
ATOM 12 ARG B 6 27.5 0.0 0.0
#
"""


def _register_test_envs(conn):
    for eid in (
        "control-plane-python",
        "gx-rfd4-proteina",
        "gx-rfpeptides",
        "ligandmpnn",
        "gx-rosetta-mcp",
        "gx-protenix",
    ):
        environments.register(
            conn,
            {
                "env_id": eid,
                "kind": "SYSTEM_BINARY",
                "python_executable": sys.executable,
                "requirements": {},
            },
            actor="wave25-ut",
        )


def _complete_turn(roots, thread_id, turn_id, cumulative_tokens, delta_tokens=100):
    """Settle a completed Codex turn through real RootDelivery.observe + _terminal."""
    roots.delivery.observe(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {"total": {"totalTokens": cumulative_tokens}},
        },
    )
    with store.transaction(roots.conn, transaction_owner="Wave25Test", operation="settle_turn", run_id=roots.run_id):
        roots.delivery._terminal(thread_id, {"id": turn_id, "status": "completed"}, measured=delta_tokens, children_known=1)
    roots.active_turns.pop(thread_id, None)


def _open_wave25_study(test_case, *, budget_pool_policy=None, extra_spec=None, input_files=None, confirm_reads=True):
    import subprocess
    work = Path(test_case.enterContext(tempfile.TemporaryDirectory()))
    if input_files is None:
        cif_path = work / "target.cif"
        cif_path.write_text(SYNTHETIC_SINGLE_CHAIN_CIF, encoding="utf-8")
        txt_path = work / "uniprot.txt"
        txt_path.write_text(
            "ID   TEST_PROTEIN\nAC   P99999;\nSQ   SEQUENCE   12 AA;\n     GGGGGMAGST VLI\n//\n",
            encoding="utf-8",
        )
        input_files = [
            {"path": str(cif_path), "role": "structure"},
            {"path": str(txt_path), "role": "sequence_record"},
        ]
    spec = {
        "research_effort": "deep",
        "input_files": input_files,
        "budget_profile": "oauth_research",
        "run_budget": {
            "api_calls": 80,
            "tokens": 200000,
            "worker_tasks": 80,
            "cpu_seconds": 60000,
            "job_submissions": 30,
            "gpu_jobs": 4,
            "gpu_minutes": 80,
            "wall_hours": 8,
        },
        "workspace_budget": {
            "api_calls": 160,
            "tokens": 400000,
            "worker_tasks": 160,
            "cpu_seconds": 120000,
            "job_submissions": 60,
            "gpu_jobs": 8,
            "gpu_minutes": 160,
            "wall_hours": 16,
        },
        "turn_token_budget": 1000,
    }
    if budget_pool_policy is not None:
        spec["budget_pool_policy"] = budget_pool_policy
    if extra_spec:
        spec.update(extra_spec)
    cfg = work / "grant.json"
    cfg.write_text(json.dumps(spec), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
            "--state", str(work / "state"),
            "--run-key", "wave25-autonomy-ut",
            "--goal", "Autonomous macrocycle and MSA planning verification.",
            "--goal-config", str(cfg),
            "--timeout", "0.001",
        ],
        env={**os.environ, "GX_CODEX_OFFLINE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    test_case.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
    from tests.scripted_read_transport import ConfirmedSurveyedStudy
    scenario = ConfirmedSurveyedStudy if confirm_reads else SurveyedStudy
    study = test_case.enterContext(scenario(work, reopen=True))
    study.next_actor("run")
    _register_test_envs(study.conn)
    return study


def _open_adhoc_module(study, key, *, inputs, sub_budget=None, budget_estimates=None, method_choices=None, communication="shared"):
    args = {
        "module_id": "ad_hoc",
        "module_version": "1",
        "focus": f"Autonomous analysis {key}",
        "expected_delivery": "Deliver structured findings and verified outputs.",
        "round": 1,
        "input_refs": list(inputs),
        "capabilities": [],
        "sub_budget": sub_budget if sub_budget is not None else {"api_calls": 10, "worker_tasks": 10},
        "operation_key": key,
        "communication": communication,
    }
    if budget_estimates is not None:
        args["budget_estimates"] = budget_estimates
    if method_choices is not None:
        args["method_choices"] = list(method_choices)
    return study.call(study.lead, "gx_open_module", args, key)


class Wave25BrainAutonomyTests(unittest.TestCase):
    """Exact failure reproduction & full Wave 2.5 positive + negative controls."""

    def test_01_exact_failure_repro_receipt_transform_atomic_select_and_root_pool(self):
        """Reproduce the exact Wave 2 live bottleneck and verify single-loop recovery:
        sub-seat has visible structure input, lacks AF3 request JSON, hasn't enabled the method,
        and omitted compute/GPU sub_budget lines.
        """
        study = _open_wave25_study(self)
        self.assertEqual(budget_pool.policy(study.conn, study.run_id), budget_pool.POLICY)
        cif_ref = study.materials[0]

        opened = _open_adhoc_module(
            study,
            "msa-and-gpu-seat",
            inputs=study.materials,
            sub_budget={"api_calls": 10, "worker_tasks": 10},  # deliberately omit cpu/gpu/job_submissions!
            budget_estimates={"cpu_seconds": 19200, "gpu_jobs": 2},
        )
        worker = study.next_actor(opened["scope"])
        worker_brief = study.brief(worker)
        self.assertIn(python_transform.TOOL_NAME, worker_brief["allowed_tools"])
        self.assertEqual(worker_brief["budget"]["budget_pool_policy"], budget_pool.POLICY)
        self.assertIn("gpu_jobs", worker_brief["budget"]["root_pooled_lines"])
        self.assertEqual(worker_brief["budget"]["available"]["gpu_jobs"], 4)
        self.assertEqual(worker_brief["budget"]["budget_estimates"], {"cpu_seconds": 19200, "gpu_jobs": 2})

        # 1) First miss: module calls af3-msa-template-search@1 omitting required request input
        #    and WITHOUT separately calling gx_select_capability first!
        bad_decision = {
            "rationale": "Run MSA search on visible target structure.",
            "ops": [
                {
                    "op": "add_node",
                    "node": "local:msa",
                    "capability": "af3-msa-template-search@1",
                    "inputs": [],
                    "question": "Search MSA for receptor.",
                }
            ],
        }
        with self.assertRaises(SchemaInvalid) as refusal:
            study.call(worker, v6_native.DECIDE, {"decision": bad_decision}, "first-miss")
        details = refusal.exception.details
        self.assertIn("prerequisite_receipt", details)
        receipt = details["prerequisite_receipt"]
        # Verify all three required answers
        self.assertEqual(receipt["missing_prerequisite"]["node_ref"], "local:msa")
        self.assertEqual(receipt["missing_prerequisite"]["capability"], "af3-msa-template-search@1")
        self.assertEqual(receipt["missing_prerequisite"]["input_port"], "in.request")
        self.assertTrue(receipt["missing_prerequisite"]["expected_contract"])

        avail_items = receipt["available_materials"]["items"]
        self.assertTrue(any(item["artifact_ref"] == cif_ref for item in avail_items))
        self.assertTrue(all("filename" in item and "media_type" in item and "origin" in item for item in avail_items))
        self.assertIn("list_more_entry", receipt["available_materials"])

        conv = receipt["conversion_entries"]
        xform_entry = next((e for e in conv["entries"] if e["kind"] == "python_transform"), None)
        self.assertIsNotNone(xform_entry, conv)
        self.assertEqual(xform_entry["tool"], python_transform.TOOL_NAME)
        suggested_refs = list(xform_entry["minimal_call"]["arguments"]["inputs"]) + [
            c["artifact_ref"] if isinstance(c, dict) else c
            for c in (xform_entry.get("candidate_inputs") or [])
        ]
        self.assertIn(cif_ref, suggested_refs)
        # Because af3-msa-template-search@3 accepts mmCIF directly, it appears as an alternative direct route!
        alt_caps = [r["capability"] for r in conv["alternative_direct_routes"]]
        self.assertIn("af3-msa-template-search@3", alt_caps)

        # Verify dual notification: Lead event + Lead brief receive the same structured receipt!
        lead_events = study.conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind=?",
            (study.run_id, prerequisites.EVENT_MISSING),
        ).fetchall()
        self.assertEqual(len(lead_events), 1)
        self.assertEqual(json.loads(lead_events[0][0])["receipt"]["missing_prerequisite"], receipt["missing_prerequisite"])
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "lead-wait")
        lead_next = study.next_actor("run")
        lead_packet = study.brief(lead_next)
        self.assertTrue(lead_packet.get("prerequisite_receipts"))
        self.assertEqual(
            lead_packet["prerequisite_receipts"][0]["receipt"]["missing_prerequisite"]["capability"],
            "af3-msa-template-search@1",
        )

        # 2) Module invokes gx_python_transform in the SAME turn to create AF3 request JSON
        xform_code = (
            "import json\n"
            f"raw = open(INPUT_MAP[{cif_ref!r}], 'r', encoding='utf-8').read()\n"
            "req = {\n"
            "    'dialect': 'alphafold3', 'version': 1, 'name': 'target_a', 'modelSeeds': [1],\n"
            "    'sequences': [{'protein': {'id': 'A', 'sequence': 'MAGSTVLI'}}]\n"
            "}\n"
            "with open(OUTPUT_PATH, 'w', encoding='utf-8') as f:\n"
            "    json.dump(req, f)\n"
        )
        xform = study.call(
            worker,
            python_transform.TOOL_NAME,
            {
                "inputs": [cif_ref],
                "code": xform_code,
                "output_filename": "af3_request.json",
                "description": "Convert mmCIF target to AF3 request JSON",
                "operation_key": "make-af3-req",
            },
            "xform-1",
        )
        req_ref = xform["artifact_ref"]
        self.assertEqual(xform["artifact_class"], "derived_transform")
        self.assertEqual(xform["kind"], "derived_transform")
        self.assertEqual(xform["parent_artifact_refs"], [cif_ref])
        self.assertTrue(xform["sha256"])
        self.assertIn(cif_ref, xform["parent_sha256s"])

        # Classification distinguishes derived_transform from job_output / model_prediction
        cls_info = v62_outputs.classify(study.conn, study.run_id, req_ref, scope=opened["scope"])
        self.assertEqual(cls_info["record_kind"], "derived_transform")
        self.assertNotEqual(cls_info["nature"], "model_prediction")

        # 3) SAME TURN: module submits gx_decide_revision with transformed artifact AND unselected method!
        good_decision = {
            "rationale": "Run af3-msa-template-search@1 using transformed AF3 request JSON.",
            "ops": [
                {
                    "op": "add_node",
                    "node": "local:msa",
                    "capability": "af3-msa-template-search@1",
                    "inputs": [req_ref],
                    "question": "Search MSA for receptor chain A.",
                }
            ],
        }
        adopted = study.call(worker, v6_native.DECIDE, {"decision": good_decision}, "atomic-dispatch")
        self.assertEqual(adopted["task_status"], "ACCEPTED")
        self.assertIn("af3-msa-template-search@1", adopted.get("atomic_selections", []))
        # Idempotent replay produces zero duplicate nodes/selections
        self.assertEqual(
            study.call(worker, v6_native.DECIDE, {"decision": good_decision}, "atomic-dispatch"),
            adopted,
        )
        self.assertEqual(study.conn.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 1)
        # Prerequisite block row was cleared upon successful admission
        self.assertEqual(study.conn.execute("SELECT count(*) FROM p0_prerequisite_blocks").fetchone()[0], 0)

        # 4) Verify root-pool on-demand reservation through budgets.reserve + settle + release!
        mod_row = study.conn.execute(
            "SELECT budget_ref FROM v62_modules WHERE scope=?", (opened["scope"],)
        ).fetchone()
        child_ref = mod_row["budget_ref"]
        parent_ref = budgets.budget_for(study.conn, run_id=study.run_id)
        amounts = {"job_submissions": 1, "cpu_seconds": 19200, "gpu_jobs": 1, "gpu_minutes": 20}
        budgets.check_job_room(study.conn, child_ref, "probe-job-1", amounts)
        hold = budgets.reserve(
            study.conn, budget_ref=child_ref, subject_kind="job", subject_id="job-root-pool-1",
            amounts=amounts, actor="jobs",
        )
        # Parent reserved immediately reflects borrowed root-pool amounts!
        parent_state = budgets.state(study.conn, parent_ref)
        self.assertEqual(parent_state["reserved"]["gpu_jobs"], 1)
        self.assertEqual(parent_state["reserved"]["gpu_minutes"], 20)
        self.assertEqual(parent_state["reserved"]["cpu_seconds"], 19200)
        self.assertEqual(parent_state["reserved"]["job_submissions"], 1)
        # Idempotent replay of reserve causes zero double-charge
        replayed_hold = budgets.reserve(
            study.conn, budget_ref=child_ref, subject_kind="job", subject_id="job-root-pool-1",
            amounts=amounts, actor="jobs",
        )
        self.assertTrue(replayed_hold["reused"])
        self.assertEqual(budgets.state(study.conn, parent_ref)["reserved"]["gpu_jobs"], 1)

        # Release (simulating job failure/abort) restores 100% of root headroom cleanly!
        budgets.release(study.conn, hold["reservation_ref"], actor="jobs", reason="simulated failure rollback")
        parent_after_release = budgets.state(study.conn, parent_ref)
        self.assertEqual(parent_after_release["reserved"].get("gpu_jobs", 0), 0)
        self.assertEqual(parent_after_release["reserved"].get("cpu_seconds", 0), 0)

        # Reserve and settle with smaller actual usage -> unused portion returns immediately to root!
        hold2 = budgets.reserve(
            study.conn, budget_ref=child_ref, subject_kind="job", subject_id="job-root-pool-2",
            amounts=amounts, actor="jobs",
        )
        budgets.settle(
            study.conn,
            hold2["reservation_ref"],
            actual={"job_submissions": 1, "cpu_seconds": 3000, "gpu_jobs": 1, "gpu_minutes": 5},
            actor="jobs",
        )
        parent_after_settle = budgets.state(study.conn, parent_ref)
        self.assertEqual(parent_after_settle["reserved"]["cpu_seconds"], 3000)
        self.assertEqual(parent_after_settle["reserved"]["gpu_minutes"], 5)
        self.assertEqual(parent_after_settle["available"]["gpu_minutes"], 75)

    def test_02_cross_seat_dedupe_2_retry_block_restart_unrelated_lit_and_independent_branch(self):
        """Identical requests reuse receipt; cross-seat 2 materially changed retries record
        persistent PrerequisiteBlock surviving restart; unrelated literature never resets count;
        transform and independent ready branches keep working; real material unblocks.
        """
        study = _open_wave25_study(self)
        cif_ref, txt_ref = study.materials[0], study.materials[1]

        m1 = _open_adhoc_module(study, "seat-1", inputs=study.materials)
        m2 = _open_adhoc_module(study, "seat-2", inputs=study.materials)
        w1 = study.next_actor(m1["scope"])
        w2 = study.next_actor(m2["scope"])

        def attempt_msa(actor, inp_list, call_id, extra_param=None):
            op = {
                "op": "add_node",
                "node": "local:msa",
                "capability": "af3-msa-template-search@1",
                "inputs": inp_list,
                "question": "Run MSA",
            }
            if extra_param:
                op["parameters"] = extra_param
            return study.call(actor, v6_native.DECIDE, {"decision": {"rationale": "Try MSA", "ops": [op]}}, call_id)

        # Initial miss (retries_used = 0): missing required request input triggers prerequisite receipt
        with self.assertRaises(SchemaInvalid) as e0:
            attempt_msa(w1, [], "miss-0")
        self.assertEqual(e0.exception.details["reason"], "prerequisite_missing")
        self.assertEqual(e0.exception.details["retries_used"], 0)
        self.assertFalse(e0.exception.details["reused_receipt"])

        # Identical request -> reuses receipt without incrementing retry count
        with self.assertRaises(SchemaInvalid) as e_dup:
            attempt_msa(w1, [], "miss-dup")
        self.assertTrue(e_dup.exception.details["reused_receipt"])
        self.assertEqual(e_dup.exception.details["retries_used"], 0)

        # Materially changed retry #1 on Seat 1 (different parameter threads=2)
        with self.assertRaises(SchemaInvalid) as e1:
            attempt_msa(w1, [], "miss-retry-1", extra_param={"threads": 2})
        self.assertEqual(e1.exception.details["reason"], "prerequisite_missing")
        self.assertEqual(e1.exception.details["retries_used"], 1)
        self.assertNotIn("prerequisite_block", e1.exception.details)

        # Materially changed retry #2 on Seat 2 (Phase 23B-1: re-evaluates cleanly without locking!)
        with self.assertRaises(SchemaInvalid) as e2:
            attempt_msa(w2, [], "miss-retry-2-seat2", extra_param={"threads": 4})
        self.assertEqual(e2.exception.details["reason"], "prerequisite_missing")
        self.assertEqual(e2.exception.details["retries_used"], 2)
        self.assertNotIn("prerequisite_block", e2.exception.details)
        self.assertTrue(e2.exception.retryable)

        # Cold DB reopen retains non-blocking receipt history (blocked=0) and even legacy blocked=1 never locks!
        with closing(store.open_store(study.state / "gx.db")) as cold:
            row = cold.execute(
                "SELECT blocked, retry_count FROM p0_prerequisite_blocks WHERE run_id=?",
                (study.run_id,),
            ).fetchone()
            self.assertEqual((row["blocked"], row["retry_count"]), (0, 2))
            cold.execute("UPDATE p0_prerequisite_blocks SET blocked=1 WHERE run_id=?", (study.run_id,))
            cold.commit()

        # Adding an UNRELATED literature paper keeps evaluation non-blocking and contract-driven
        lit_art = ArtifactService(study.conn).put(
            run_id=study.run_id,
            content="Unrelated review paper discussing enzyme immobilization kinetics.",
            kind="operator_source",
            media_type="text/plain",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(study.conn, study.run_id, lit_art, source="unrelated-paper-2026")
        with self.assertRaises(SchemaInvalid) as e_still:
            attempt_msa(w1, [], "after-unrelated-lit")
        self.assertEqual(e_still.exception.details["reason"], "prerequisite_missing")
        self.assertNotIn("prerequisite_block", e_still.exception.details)

        # Independent ready branch/method (af3-msa-template-search@3 on cif_ref) STILL dispatches unimpeded!
        independent = study.call(
            w2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Take alternative direct route af3-msa-template-search@3 on mmCIF.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:msa-v2",
                            "capability": "af3-msa-template-search@3",
                            "inputs": [cif_ref],
                            "question": "Run normalized MSA directly from structure.",
                        }
                    ],
                }
            },
            "independent-v2-route",
        )
        self.assertEqual(independent["task_status"], "ACCEPTED")

        # Conversion via gx_python_transform ALSO still works while @1 is blocked, AND unblocks @1!
        xform = study.call(
            w1,
            python_transform.TOOL_NAME,
            {
                "inputs": [cif_ref],
                "output_filename": "req_unblock.json",
                "code": (
                    "import json\n"
                    "req = {'dialect': 'alphafold3', 'version': 1, 'name': 'unblock', 'modelSeeds': [1], "
                    "'sequences': [{'protein': {'id': 'A', 'sequence': 'MAGSTVLI'}}]}\n"
                    "open(OUTPUT_PATH, 'w').write(json.dumps(req))\n"
                ),
            },
            "xform-unblock",
        )
        unblocked = attempt_msa(w1, [xform["artifact_ref"]], "msa-v1-unblocked")
        self.assertEqual(unblocked["task_status"], "ACCEPTED")

    def test_03_field_spelling_error_returns_valid_syntax_directly(self):
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]
        m = _open_adhoc_module(study, "typo-seat", inputs=study.materials)
        w = study.next_actor(m["scope"])

        # Unambiguous field aliases & spellings normalize in-place in the SAME request before
        # original authorization, material, budget, and idempotency checks!
        misspelled = {
            "rationale": "Run normalized MSA search.",
            "ops": [
                {
                    "op": "run_job",
                    "capability_id": "af3-msa-template-search@3",
                    "input_refs": [cif_ref],
                    "params": {"threads": 4},
                    "scientific_question": "Search MSA for receptor.",
                }
            ],
        }
        ok = study.call(w, v6_native.DECIDE, {"decision": misspelled}, "typo-1")
        self.assertEqual(ok["task_status"], "ACCEPTED")
        self.assertEqual(ok["resolved_ops"][0]["spec"]["op"], "add_node")
        self.assertEqual(ok["resolved_ops"][0]["spec"]["capability"], "af3-msa-template-search@3")
        self.assertEqual(ok["resolved_ops"][0]["spec"]["inputs"], [cif_ref])
        # Exact replay preserves idempotency cleanly!
        replay = study.call(w, v6_native.DECIDE, {"decision": misspelled}, "typo-1")
        self.assertEqual(replay, ok)

        # Conflicting aliases MUST NOT be guessed — still rejected with ambiguous_field_alias!
        m2 = _open_adhoc_module(study, "typo-conflict-seat", inputs=study.materials)
        w2 = study.next_actor(m2["scope"])
        conflicting = {
            "rationale": "Conflicting alias test.",
            "ops": [
                {
                    "op": "add_node",
                    "capability": "af3-msa-template-search@3",
                    "capability_id": "af3-msa-template-search@1",
                    "inputs": [cif_ref],
                    "question": "Conflict check.",
                }
            ],
        }
        with self.assertRaises(SchemaInvalid) as err:
            study.call(w2, v6_native.DECIDE, {"decision": conflicting}, "typo-conflict")
        self.assertEqual(err.exception.details["reason"], "ambiguous_field_alias")

    def test_04_atomic_select_version_disambiguation_bans_disables_and_rollback(self):
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]
        goal_row = study.conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (study.run_id,)).fetchone()
        scope_info = atomic_select.authorized_scope(study.conn, study.run_id, goal_row, scope="run")

        # 1) Unique default published version binds directly when @version omitted
        resolved, choices, reason = atomic_select.resolve_capability_ref("rfd4-macrocycle-design", scope_info)
        self.assertEqual((resolved, choices, reason), ("rfd4-macrocycle-design@3", [], None))

        # 2) Verified default-routed families bind directly while co-equal unrouted families return choices list
        resolved_tp, choices_tp, reason_tp = atomic_select.resolve_capability_ref("macrocycle-target-prep", scope_info)
        self.assertEqual((resolved_tp, choices_tp, reason_tp), ("macrocycle-target-prep@7", [], None))
        resolved_bg, choices_bg, reason_bg = atomic_select.resolve_capability_ref("macrocycle-boltzgen-generate", scope_info)
        self.assertEqual((resolved_bg, choices_bg, reason_bg), ("macrocycle-boltzgen-generate@6", [], None))
        resolved2, choices2, reason2 = atomic_select.resolve_capability_ref("catapro-activity", scope_info)
        self.assertIsNone(resolved2)
        self.assertEqual(reason2, "selection_required")
        self.assertTrue({"catapro-activity@1", "catapro-activity@2"}.issubset(set(choices2)))

        # 3) Rollback atomicity: invalid op alongside an unselected method leaves method NOT enabled
        m = _open_adhoc_module(study, "rollback-seat", inputs=study.materials)
        w = study.next_actor(m["scope"])
        with self.assertRaises(ScopeDenied):
            study.call(
                w,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Atomic rollback test.",
                        "ops": [
                            {
                                "op": "add_node",
                                "node": "local:good",
                                "capability": "af3-msa-template-search@3",
                                "inputs": [cif_ref],
                                "question": "Valid node.",
                            },
                            {
                                "op": "add_node",
                                "node": "local:bad-ref",
                                "capability": "af3-msa-template-search@3",
                                "inputs": ["gxa_nonexistent_secret"],
                                "question": "Invalid invisible input.",
                            },
                        ],
                    }
                },
                "atomic-rollback",
            )
        self.assertEqual(module_methods.revision(study.conn, study.run_id, m["scope"]), 0)
        self.assertEqual(study.conn.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 0)

        # 4) Explicit disable ALWAYS takes precedence over atomic select+dispatch
        cap_to_disable = "af3-msa-template-search@3"
        inputs_doc = json.loads(
            study.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (study.run_id,)).fetchone()[0]
        )["inputs"]
        opt = capability_views.active_options(study.conn, study.run_id, inputs_doc)[cap_to_disable]
        capability_views.change(
            study.conn, study.run_id, enable=cap_to_disable, provider=opt["provider"],
            expected_digest=opt["digest"], expected_provider_digest=opt["provider_digest"],
            expected_revision=0, request_id="enable-first",
        )
        capability_views.change(
            study.conn, study.run_id, disable=cap_to_disable,
            expected_revision=1, request_id="explicit-disable",
        )
        with self.assertRaises(ScopeDenied):
            study.call(
                w,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Should refuse explicitly disabled method.",
                        "ops": [
                            {
                                "op": "add_node",
                                "node": "local:disabled",
                                "capability": cap_to_disable,
                                "inputs": [cif_ref],
                                "question": "Try disabled method.",
                            }
                        ],
                    }
                },
                "try-disabled",
            )

    def test_05_budget_pool_hard_cap_zero_sibling_isolation_concurrency_and_legacy_policy(self):
        """Test explicit hard cap 0, sibling committed allowance non-double-spend, concurrent race,
        shortfall reporting (requested/available/short_by), and legacy vs new policy side-by-side.
        """
        # Part A: new root_on_demand/1 policy
        study = _open_wave25_study(
            self,
            extra_spec={
                "run_budget": {
                    "api_calls": 80, "tokens": 200000, "worker_tasks": 80,
                    "cpu_seconds": 60000, "job_submissions": 20,
                    "gpu_jobs": 2, "gpu_minutes": 40, "wall_hours": 8,
                },
            },
        )
        # 1) Explicit hard cap gpu_jobs=0 on child MUST fail and NEVER borrow from root!
        m_zero = _open_adhoc_module(
            study, "hard-zero", inputs=study.materials,
            sub_budget={"api_calls": 4, "worker_tasks": 4, "gpu_jobs": 0},
        )
        zero_budget = study.conn.execute(
            "SELECT budget_ref FROM v62_modules WHERE scope=?", (m_zero["scope"],)
        ).fetchone()["budget_ref"]
        with self.assertRaises(BudgetExceeded) as err_zero:
            budgets.reserve(
                study.conn, budget_ref=zero_budget, subject_kind="job", subject_id="gpu-on-zero",
                amounts={"job_submissions": 1, "cpu_seconds": 600, "gpu_jobs": 1, "gpu_minutes": 10},
                actor="jobs",
            )
        self.assertEqual(err_zero.exception.details["requested"], 1)
        self.assertEqual(err_zero.exception.details["available"], 0)
        self.assertEqual(err_zero.exception.details["short_by"], 1)

        # 2) Sibling with committed explicit gpu_jobs=1 leaves only 1 unallocated on root (2 - 1 = 1)
        _open_adhoc_module(
            study, "sibling-committed", inputs=study.materials,
            sub_budget={"api_calls": 4, "worker_tasks": 4, "gpu_jobs": 1, "gpu_minutes": 20},
        )
        m_pool_a = _open_adhoc_module(study, "pooled-a", inputs=study.materials)
        m_pool_b = _open_adhoc_module(study, "pooled-b", inputs=study.materials)
        ref_a = study.conn.execute(
            "SELECT budget_ref FROM v62_modules WHERE scope=?", (m_pool_a["scope"],)
        ).fetchone()["budget_ref"]
        ref_b = study.conn.execute(
            "SELECT budget_ref FROM v62_modules WHERE scope=?", (m_pool_b["scope"],)
        ).fetchone()["budget_ref"]

        # Requesting 2 gpu_jobs from pooled-a reports requested=2, available=1, short_by=1 in one shot!
        with self.assertRaises(BudgetExceeded) as err_short:
            budgets.check_job_room(
                study.conn, ref_a, "too-big",
                {"job_submissions": 1, "cpu_seconds": 600, "gpu_jobs": 2, "gpu_minutes": 20},
            )
        s0 = err_short.exception.details["shortfalls"][0]
        self.assertEqual((s0["key"], s0["requested"], s0["available"], s0["short_by"]), ("gpu_jobs", 2, 1, 1))

        # 3) Concurrent submissions from pooled-a and pooled-b racing for the last 1 unallocated gpu_job!
        barrier = Barrier(2, timeout=15)
        db_path = study.state / "gx.db"

        def race(bref, jid):
            with closing(store.open_store(db_path)) as conn:
                barrier.wait()
                try:
                    budgets.reserve(
                        conn, budget_ref=bref, subject_kind="job", subject_id=jid,
                        amounts={"job_submissions": 1, "cpu_seconds": 600, "gpu_jobs": 1, "gpu_minutes": 15},
                        actor="jobs",
                    )
                    return "WON"
                except BudgetExceeded:
                    return "LOST"

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda p: race(*p), [(ref_a, "race-a"), (ref_b, "race-b")]))
        self.assertCountEqual(outcomes, ["WON", "LOST"])
        parent_ref = budgets.budget_for(study.conn, run_id=study.run_id)
        # Sibling committed (1) + 1 winner (1) = 2 reserved; zero double-spend!
        self.assertEqual(budgets.state(study.conn, parent_ref)["reserved"]["gpu_jobs"], 2)

        # Part B: legacy/1 policy in the exact same implementation refuses omitted gpu_jobs
        legacy = _open_wave25_study(self, budget_pool_policy=budget_pool.LEGACY_POLICY)
        self.assertEqual(budget_pool.policy(legacy.conn, legacy.run_id), budget_pool.LEGACY_POLICY)
        m_leg = _open_adhoc_module(
            legacy, "legacy-mod", inputs=legacy.materials,
            sub_budget={"api_calls": 4, "worker_tasks": 4},
        )
        leg_ref = legacy.conn.execute(
            "SELECT budget_ref FROM v62_modules WHERE scope=?", (m_leg["scope"],)
        ).fetchone()["budget_ref"]
        with self.assertRaises(BudgetExceeded) as err_leg:
            budgets.reserve(
                legacy.conn, budget_ref=leg_ref, subject_kind="job", subject_id="legacy-gpu",
                amounts={"job_submissions": 1, "cpu_seconds": 600, "gpu_jobs": 1, "gpu_minutes": 10},
                actor="jobs",
            )
        self.assertIn("no '", err_leg.exception.message)

    def test_06_transform_sandbox_prediction_port_isolation_and_holdout_ancestry(self):
        """gx_python_transform blocks outbound networking & invalid outputs; derived_transform
        cannot satisfy prediction-evidence ports; Holdout ancestry traces through transforms.
        """
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]

        # 1) Outbound network blocked inside gx_python_transform
        with self.assertRaises(SchemaInvalid) as net_err:
            study.call(
                study.lead,
                python_transform.TOOL_NAME,
                {
                    "inputs": [cif_ref],
                    "output_filename": "net.txt",
                    "code": "import socket\ns = socket.socket()\nopen(OUTPUT_PATH, 'w').write('bad')\n",
                },
                "net-block",
            )
        self.assertEqual(net_err.exception.details["reason"], "transform_script_failed")
        self.assertIn("Outbound network access is disabled", net_err.exception.details.get("stderr_excerpt", ""))

        # 2) Disallowed output extension rejected
        with self.assertRaises(SchemaInvalid):
            study.call(
                study.lead,
                python_transform.TOOL_NAME,
                {
                    "inputs": [cif_ref],
                    "output_filename": "evil.sh",
                    "code": "open(OUTPUT_PATH, 'w').write('#!/bin/sh\\n')\n",
                },
                "bad-ext",
            )

        # 3) Valid transform of Holdout artifact -> Holdout ancestry catches derivative!
        xform = study.call(
            study.lead,
            python_transform.TOOL_NAME,
            {
                "inputs": [cif_ref],
                "output_filename": "fake_prediction.json",
                "code": "import json\nopen(OUTPUT_PATH, 'w').write(json.dumps({'predicted_iptm': 0.99}))\n",
            },
            "fake-pred",
        )
        derived_ref = xform["artifact_ref"]
        holdout = recipe_holdout.Holdout(study.conn, cif_ref)
        self.assertTrue(holdout.overlaps(derived_ref))
        with self.assertRaises(SchemaInvalid):
            holdout.require_development([derived_ref])

        # 4) derived_transform REJECTED on prediction-evidence ports (gx_stage_claim model_executed + v6_jobs port guard)
        latest_cursor = study.conn.execute("SELECT MAX(event_id) FROM events").fetchone()[0]
        lead_task = dict(study.conn.execute(
            "SELECT dt.*, c.event_cursor FROM v6_decision_tasks dt JOIN research_contexts c USING(context_ref) "
            "WHERE dt.task_id=?",
            (study.lead.task_id,),
        ).fetchone())
        lead_task["event_cursor"] = latest_cursor
        with self.assertRaises(SchemaInvalid):
            v6_claims.evidence_grade(
                study.conn,
                lead_task,
                {
                    "evidence_refs": [derived_ref],
                    "evidence_check": {"grade": "model_executed", "source_ref": derived_ref},
                },
            )
        fake_method = {
            "capability_id": "synthetic-evaluator",
            "version": "1",
            "method_card": {"applicable_domain": {"prediction": {"requires_nature": "model_prediction"}}},
        }
        with self.assertRaises(ScopeDenied) as port_err:
            v6_jobs._forbid_derived_on_prediction_ports(
                study.conn, study.run_id, "synthetic-evaluator@1", fake_method, ["prediction"], [derived_ref], {}
            )
        self.assertEqual(port_err.exception.details["reason"], "derived_transform_not_prediction")

    def test_07_msa_normalization_explicit_artifact_no_false_conflict_and_cjk_catalog(self):
        """Explicit artifact_id (6EQE.cif) extracts its own polymer sequence deterministically even
        when full-length A0A0K8P6T7.txt is also in workspace; multi-chain ambiguity escalates.
        """
        # 1) Real 6EQE.cif vs A0A0K8P6T7.txt present together -> zero false conflict!
        if REAL_6EQE_CIF.is_file() and REAL_UNIPROT_TXT.is_file():
            req, meta = msa_inputs.normalize_to_af3_request(
                REAL_6EQE_CIF.read_bytes(), filename="6EQE.cif", media_type="chemical/x-mmcif"
            )
            self.assertEqual(meta["input_kind"], "mmcif_structure")
            self.assertEqual(meta["selected_chain"], "A")
            self.assertEqual(req["sequences"][0]["protein"]["id"], "A")
            seq_len = len(req["sequences"][0]["protein"]["sequence"])
            self.assertGreaterEqual(seq_len, 250)
            self.assertLessEqual(seq_len, 270)  # mature 6EQE chain A (~263 aa), NOT 290 aa UniProt with signal peptide!

        # 2) TargetSpec JSON normalization
        ts_bytes = json.dumps({
            "schema": "gx.target_spec/2",
            "target_id": "ispetase_6eqe",
            "target_chain_id": "A",
            "target_sequence": "MAGSTVLIWY",
        }).encode("utf-8")
        ts_req, ts_meta = msa_inputs.normalize_to_af3_request(ts_bytes, filename="target-spec.json")
        self.assertEqual(ts_meta["input_kind"], "target_spec_json")
        self.assertEqual(ts_req["sequences"][0]["protein"]["sequence"], "MAGSTVLIWY")

        # 3) FASTA normalization
        fa_req, fa_meta = msa_inputs.normalize_to_af3_request(b">enzyme_A\nMAGSTVLIWY\n", filename="query.fasta")
        self.assertEqual(fa_meta["input_kind"], "fasta")
        self.assertEqual(fa_req["sequences"][0]["protein"]["sequence"], "MAGSTVLIWY")

        # 4) Multi-chain structure without chain_id or TargetSpec escalates; WITH chain_id or TargetSpec resolves!
        with self.assertRaises(SchemaInvalid) as multi_err:
            msa_inputs.normalize_to_af3_request(SYNTHETIC_MULTICHAIN_CIF.encode("utf-8"), filename="multi.cif")
        self.assertEqual(multi_err.exception.details["reason"], "ambiguous_multichain_structure")
        self.assertEqual(multi_err.exception.details["options"], ["A", "B"])

        resolved_b, meta_b = msa_inputs.normalize_to_af3_request(
            SYNTHETIC_MULTICHAIN_CIF.encode("utf-8"), filename="multi.cif", chain_id="B"
        )
        self.assertEqual(meta_b["selected_chain"], "B")
        self.assertEqual(resolved_b["sequences"][0]["protein"]["sequence"], "WYFHKR")

        resolved_via_ts, meta_ts = msa_inputs.normalize_to_af3_request(
            SYNTHETIC_MULTICHAIN_CIF.encode("utf-8"),
            filename="multi.cif",
            target_spec_bytes=json.dumps({"schema": "gx.target_spec/2", "target_chain_id": "A"}).encode("utf-8"),
        )
        self.assertEqual(meta_ts["selected_chain"], "A")
        self.assertEqual(meta_ts["chain_selection_source"], "target_spec.target_chain_id")
        self.assertEqual(resolved_via_ts["sequences"][0]["protein"]["sequence"], "MAGSTV")

        # 5) Simplified & Traditional Chinese catalog discovery ranks fast colabfold-mmseqs-search@2 #1
        #    ahead of slow af3-msa-template-search@3 while keeping historical @1/@2 directly inspectable and runnable.
        study = _open_wave25_study(self)
        q_trad = study.call(study.lead, "gx_query_catalog", {"kind": "all", "query": "多序列比對", "limit": 15}, "q-trad")
        q_simp = study.call(study.lead, "gx_query_catalog", {"kind": "all", "query": "多序列比对", "limit": 15}, "q-simp")
        refs_trad = [item["reference"] for item in q_trad["items"]]
        refs_simp = [item["reference"] for item in q_simp["items"]]
        self.assertEqual(refs_trad, refs_simp)
        self.assertEqual(refs_trad[0], "colabfold-mmseqs-search@2")
        self.assertIn("af3-msa-template-search@3", refs_trad[:6])
        self.assertLess(refs_trad.index("colabfold-mmseqs-search@2"), refs_trad.index("af3-msa-template-search@3"))
        self.assertIn("protenix-v2-fold-msa@1", refs_trad[:4])
        q_v1 = study.call(
            study.lead, "gx_query_catalog",
            {"kind": "method", "reference": "af3-msa-template-search@1"},
            "q-v1",
        )
        self.assertEqual(q_v1["reference"], "af3-msa-template-search@1")

        # 6) Step 8B additive CONTRACT_SHA + historical migration pin preserved!
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142",
        )
        self.assertIn(
            "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450",
            contracts.additive_schema_sources(),
        )

    def test_08_working_plan_policy_no_opening_gate_revisable_unclear_and_precise_pi_hold(self):
        """Behavior 1 (Wave 2.5+): gx.working_plan/1 removes opening gate, keeps working_plan revisable
        without shrinking allowed_methods, enforces precise single-method PI disables without collateral
        damage, and preserves gx.method_scope/1 legacy replay cleanly.
        """
        import subprocess
        from acceptance.v622.test_close import CloseStudy

        # Part A: default gx.working_plan/1 with a precise PI single-source disable
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cif_path = work / "target.cif"
        cif_path.write_text(SYNTHETIC_SINGLE_CHAIN_CIF, encoding="utf-8")
        cfg = work / "grant.json"
        cfg.write_text(json.dumps({
            "research_effort": "deep",
            "input_files": [{"path": str(cif_path), "role": "structure"}],
            "disabled_capabilities": ["xiaohongshu-search@1"],
            "run_budget": {
                "api_calls": 80, "tokens": 200000, "worker_tasks": 80,
                "cpu_seconds": 60000, "job_submissions": 30,
                "gpu_jobs": 4, "gpu_minutes": 80, "wall_hours": 8,
            },
            "workspace_budget": {
                "api_calls": 160, "tokens": 400000, "worker_tasks": 160,
                "cpu_seconds": 120000, "job_submissions": 60,
                "gpu_jobs": 8, "gpu_minutes": 160, "wall_hours": 16,
            },
            "turn_token_budget": 1000,
        }), encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work / "state"),
                "--run-key", "wp-open-ut",
                "--goal", "Explore public sources and macrocycle design; hold xiaohongshu until PI confirms.",
                "--goal-config", str(cfg),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
        with CloseStudy(work, reopen=True) as s:
            _register_test_envs(s.conn)
            lead = s.next_actor("run")
            self.assertEqual(pi_method_scope.policy(s.conn, s.run_id), pi_method_scope.POLICY_WORKING_PLAN)
            lead_brief = s.brief(lead)
            self.assertEqual(lead_brief["pi_method_scope"]["policy"], pi_method_scope.POLICY_WORKING_PLAN)
            self.assertEqual(lead_brief["pi_method_scope"]["status"], "open")
            self.assertIn("xiaohongshu-search@1", lead_brief["pi_method_scope"].get("pi_disabled_capabilities", []))

            # 1) Lead can update working_plan marking macrocycle_design / rfd4 as 'unclear' + 'defer'
            #    WITHOUT losing them from allowed_methods!
            q1 = s.call(
                lead, "gx_query_catalog",
                {
                    "kind": "all",
                    "working_plan": [
                        {"kind": "unclear", "targets": ["macrocycle_design"], "note": "Check literature first"},
                        {"kind": "defer", "targets": ["rfd4-macrocycle-design@2"], "note": "Wait for structure QC"},
                    ],
                },
                "wp-1",
            )
            self.assertEqual(q1["working_plan"]["plan_version"], 1)
            allowed_after_unclear = pi_method_scope.ceiling(s.conn, s.run_id)
            self.assertIn("rfd4-macrocycle-design@2", allowed_after_unclear)
            self.assertIn("af3-msa-template-search@3", allowed_after_unclear)
            self.assertIn("literature-query@2", allowed_after_unclear)
            # Only the explicitly PI-disabled source is excluded!
            self.assertNotIn("xiaohongshu-search@1", allowed_after_unclear)

            # 2) Lead can revise working_plan freely on a later call (no immutability lock)
            q2 = s.call(
                lead, "gx_query_catalog",
                {
                    "kind": "all",
                    "query": "MSA",
                    "working_plan": [
                        {"kind": "defer", "targets": ["af3-msa-template-search@3"], "note": "Initially deferred"},
                    ],
                },
                "wp-2",
            )
            self.assertEqual(q2["working_plan"]["plan_version"], 2)

            # 3) Precise PI hold blocks ONLY xiaohongshu-search@1; other tools dispatch immediately!
            with self.assertRaises(ScopeDenied):
                s.call(
                    lead, v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Try PI-disabled source.",
                            "ops": [{
                                "op": "add_node",
                                "capability": "xiaohongshu-search@1",
                                "inputs": [],
                                "parameters": {"query": "enzyme"},
                                "question": "Check social posts.",
                            }],
                        }
                    },
                    "blocked-xhs",
                )

            # 4) Lead changes its mind and directly dispatches previously deferred af3-msa-template-search@3
            #    in a single step WITHOUT requesting permission recovery — receives non-blocking advisory!
            admitted = s.call(
                lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Proceed directly with af3-msa-template-search@3 after checking inputs.",
                        "ops": [{
                            "op": "add_node",
                            "capability": "af3-msa-template-search@3",
                            "inputs": [s.materials[0]],
                            "question": "Generate MSA from structure directly.",
                        }],
                    }
                },
                "direct-after-defer",
            )
            self.assertEqual(admitted["task_status"], "ACCEPTED")
            self.assertIn("af3-msa-template-search@3", admitted.get("atomic_selections", []))
            advisories = admitted.get("working_plan_advisory", [])
            self.assertTrue(advisories)
            self.assertFalse(advisories[0]["blocking"])
            self.assertEqual(advisories[0]["capability"], "af3-msa-template-search@3")

        # Part B: Turn 1 direct dispatch WITHOUT ANY prior gx_query_catalog call (zero opening gate!)
        work_direct = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cif2 = work_direct / "target.cif"
        cif2.write_text(SYNTHETIC_SINGLE_CHAIN_CIF, encoding="utf-8")
        cfg2 = work_direct / "grant.json"
        cfg2.write_text(json.dumps({
            "research_effort": "deep",
            "input_files": [{"path": str(cif2), "role": "structure"}],
            "run_budget": {
                "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                "cpu_seconds": 60000, "job_submissions": 20,
                "gpu_jobs": 2, "gpu_minutes": 40, "wall_hours": 4,
            },
            "workspace_budget": {
                "api_calls": 80, "tokens": 200000, "worker_tasks": 80,
                "cpu_seconds": 120000, "job_submissions": 40,
                "gpu_jobs": 4, "gpu_minutes": 80, "wall_hours": 8,
            },
            "turn_token_budget": 1000,
        }), encoding="utf-8")
        proc2 = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work_direct / "state"),
                "--run-key", "no-gate-turn1",
                "--goal", "Run MSA directly from Turn 1 with zero catalog gate.",
                "--goal-config", str(cfg2),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc2.returncode, 75, proc2.stdout + proc2.stderr)
        with CloseStudy(work_direct, reopen=True) as s2:
            _register_test_envs(s2.conn)
            lead2 = s2.next_actor("run")
            # Zero gx_query_catalog calls made; Turn 1 gx_decide_revision succeeds immediately!
            res_t1 = s2.call(
                lead2, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Direct Turn 1 dispatch without opening survey gate.",
                        "ops": [{
                            "op": "add_node",
                            "capability": "af3-msa-template-search@3",
                            "inputs": [s2.materials[0]],
                            "question": "Direct Turn 1 MSA.",
                        }],
                    }
                },
                "turn1-direct",
            )
            self.assertEqual(res_t1["task_status"], "ACCEPTED")
            self.assertEqual(
                s2.conn.execute("SELECT COUNT(*) FROM events WHERE kind='research.catalog.surveyed'").fetchone()[0], 0
            )

        # Part C: Legacy policy gx.method_scope/1 preserves strict opening gate and unclear hold
        work_leg = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg_leg = work_leg / "grant.json"
        cfg_leg.write_text(json.dumps({
            "research_effort": "quick",
            "method_scope_policy": pi_method_scope.POLICY_LEGACY,
        }), encoding="utf-8")
        proc3 = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work_leg / "state"),
                "--run-key", "legacy-policy-ut",
                "--goal", "Check whether repository use is permitted.",
                "--goal-config", str(cfg_leg),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc3.returncode, 75, proc3.stdout + proc3.stderr)
        with CloseStudy(work_leg, reopen=True) as s_leg:
            lead_leg = s_leg.next_actor("run")
            self.assertEqual(pi_method_scope.policy(s_leg.conn, s_leg.run_id), pi_method_scope.POLICY_LEGACY)
            with self.assertRaises(SchemaInvalid) as gate_err:
                s_leg.call(lead_leg, v6_native.DECIDE, {"decision": draft()}, "premature-leg")
            self.assertEqual(gate_err.exception.details["reason"], "CATALOG_SURVEY_REQUIRED")
            with self.assertRaises(SchemaInvalid) as scope_err:
                s_leg.call(lead_leg, "gx_query_catalog", {"kind": "all"}, "missing-scope-leg")
            self.assertEqual(scope_err.exception.details["reason"], "PI_METHOD_INTERPRETATION_REQUIRED")

    def test_09_single_step_gpu_dispatch_bool_coercion_non_prereq_and_transform_full_lifecycle(self):
        """Behavior 2 (Wave 2.5+): single-step GPU/large-CPU dispatch without open_branch, structured
        BudgetExceeded when root pool is short, bool->string param coercion, strict non-prereq
        classification, semantic watch protection, and gx_python_transform -> report -> close_run.
        """
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]

        # 1) Pure-format boolean parameter coercion (templates: True -> "true") on af3-msa-template-search@1
        xform_lead = study.call(
            study.lead, python_transform.TOOL_NAME,
            {
                "inputs": [cif_ref],
                "output_filename": "req_bool.json",
                "code": (
                    "import json\n"
                    "req = {'dialect':'alphafold3','version':1,'name':'t','modelSeeds':[1],"
                    "'sequences':[{'protein':{'id':'A','sequence':'MAGSTVLI'}}]}\n"
                    "open(OUTPUT_PATH,'w').write(json.dumps(req))\n"
                ),
            },
            "lead-xform-req",
        )
        req_ref = xform_lead["artifact_ref"]

        # 2) Non-prerequisite errors: excess inputs on zero-input literature-query@2 NEVER record PrerequisiteBlock
        #    and NEVER suggest gx_python_transform; instead return concise valid_syntax!
        with self.assertRaises(SchemaInvalid) as lit_err:
            study.call(
                study.lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Search literature.",
                        "ops": [{
                            "op": "add_node",
                            "capability": "literature-query@2",
                            "inputs": [cif_ref],  # excess input on inputs=[] tool!
                            "parameters": {"query": "IsPETase"},
                            "question": "Find papers.",
                        }],
                    }
                },
                "lit-excess-input",
            )
        self.assertEqual(lit_err.exception.details.get("reason"), "unexpected_inputs")
        self.assertNotIn("prerequisite_receipt", lit_err.exception.details)
        add_ops = [op for op in lit_err.exception.details["valid_syntax"]["ops"] if op.get("op") == "add_node"]
        self.assertEqual(len(add_ops), 1)
        self.assertEqual(add_ops[0]["inputs"], [])
        self.assertEqual(
            study.conn.execute("SELECT COUNT(*) FROM p0_prerequisite_blocks WHERE run_id=?", (study.run_id,)).fetchone()[0],
            0,
        )

        # 3) Semantic watch protection: invalid watch subject is refused with valid_subject_refs (never fabricated)
        with self.assertRaises(SchemaInvalid) as watch_err:
            study.call(
                study.lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Wait on nonexistent watch subject.",
                        "ops": [],
                        "reconsider_when": [{"event": "evidence_added", "subject_ref": "nonexistent_subject_xyz"}],
                    }
                },
                "bad-watch-subject",
            )
        self.assertEqual(watch_err.exception.details.get("reason"), "invalid_watch_subject")
        self.assertIn("run", watch_err.exception.details.get("valid_subject_refs", []))

        # 4) Single-step large-CPU dispatch WITHOUT open_branch + bool parameter coercion (templates: True)
        ok_msa = study.call(
            study.lead, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Single-step MSA with bool parameter and implicit root-pool branch.",
                    "ops": [{
                        "op": "add_node",
                        "capability": "af3-msa-template-search@1",
                        "inputs": [req_ref],
                        "parameters": {"templates": True},
                        "question": "Search MSA with templates.",
                    }],
                }
            },
            "single-step-msa-bool",
        )
        self.assertEqual(ok_msa["task_status"], "ACCEPTED")
        self.assertIn("af3-msa-template-search@1", ok_msa.get("atomic_selections", []))
        # Verify atomic_selection=True and decision_ref stamped on research.capabilities.changed!
        ev_payload = json.loads(
            study.conn.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind='research.capabilities.changed' ORDER BY event_id DESC LIMIT 1",
                (study.run_id,),
            ).fetchone()[0]
        )
        self.assertTrue(ev_payload.get("atomic_selection"))
        self.assertEqual(ev_payload.get("decision_ref"), ok_msa["decision_ref"])

        # 5) Single-step GPU dispatch when root pool has gpu_jobs=0 -> structured BudgetExceeded (NOT branch_selection_required)
        study_nogpu = _open_wave25_study(
            self,
            extra_spec={
                "run_budget": {
                    "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                    "cpu_seconds": 60000, "job_submissions": 20,
                    "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
                },
            },
        )
        with self.assertRaises(BudgetExceeded) as gpu_short:
            study_nogpu.call(
                study_nogpu.lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Attempt single-step GPU job on zero-GPU budget.",
                        "ops": [{
                            "op": "add_node",
                            "capability": "rfd4-macrocycle-design@2",
                            "inputs": [study_nogpu.materials[0]],
                            "question": "Design macrocycle.",
                        }],
                    }
                },
                "gpu-short-direct",
            )
        self.assertEqual(gpu_short.exception.details["key"], "gpu_jobs")
        self.assertEqual(gpu_short.exception.details["available"], 0)
        self.assertGreaterEqual(gpu_short.exception.details["short_by"], 1)

        # 6) Full gx_python_transform -> module report (COMPLETE) -> Lead close_run lifecycle (ZERO KeyError!)
        study_lc = _open_wave25_study(self)
        m_watch = _open_adhoc_module(study_lc, "watch-self-mod", inputs=study_lc.materials)
        w_watch = study_lc.next_actor(m_watch["scope"])
        # Verify module_instance_id is accepted as a valid watch subject on module!
        mod_wait = study_lc.call(
            w_watch, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Record watch referencing own module_instance_id.",
                    "ops": [],
                    "reconsider_when": [{"event": "evidence_added", "subject_ref": m_watch["module_instance_id"]}],
                }
            },
            "mod-watch-self",
        )
        self.assertEqual(mod_wait["task_status"], "ACCEPTED")
        m_lc = _open_adhoc_module(study_lc, "xform-lifecycle", inputs=study_lc.materials)
        w_lc2 = study_lc.next_actor(m_lc["scope"])
        mod_xf = study_lc.call(
            w_lc2, python_transform.TOOL_NAME,
            {
                "inputs": [study_lc.materials[0]],
                "output_filename": "summary_coords.json",
                "code": (
                    "import json\n"
                    f"text = open(INPUT_MAP[{study_lc.materials[0]!r}]).read()\n"
                    "open(OUTPUT_PATH,'w').write(json.dumps({'lines': len(text.splitlines())}))\n"
                ),
            },
            "mod-xform-1",
        )
        rep = study_lc.call(
            w_lc2, v62_native.REPORT,
            {
                "operation_key": "rep-xform-1",
                "status": "COMPLETE",
                "findings": [{
                    "text": "Extracted structure line count into derived JSON summary without error.",
                    "source_refs": [mod_xf["artifact_ref"], study_lc.materials[0]],
                    "kind": "observation",
                }],
                "artifact_refs": [mod_xf["artifact_ref"]],
                "gaps": [],
                "next_steps": ["Proceed to downstream analysis."],
            },
            "submit-xform-rep",
        )
        self.assertEqual(rep["status"], "COMPLETE")
        # Cancel the watch-only module cleanly and seal Run Lead before closing
        study_lc.call(
            study_lc.lead, v62_native.CANCEL,
            {"module_instance_id": m_watch["module_instance_id"], "reason": "Watch test completed.", "operation_key": "cancel-watch-mod"},
            "cancel-watch-mod",
        )
        study_lc.call(study_lc.lead, v6_native.DECIDE, {"decision": draft()}, "lead-seal")
        lead_close = study_lc.next_actor("run")
        closed = study_lc.call(
            lead_close, v6_native.CLOSE,
            {
                "conclusion": "Completed transform-backed module report and verified full close lifecycle.",
                "evidence_refs": [rep["report_ref"], study_lc.materials[0]],
                "unresolved": [],
            },
            "close-xform-run",
        )
        self.assertEqual(closed["task_status"], "ACCEPTED")

    def test_10_same_pool_native_subagent_extended_tools_boundaries_and_single_billing(self):
        """Behavior 3 (Wave 2.5+): verified direct same-pool native subagent on multi_agent seat can call
        gx_read_artifact, gx_query_catalog (read-only), gx_read_source, gx_task_context, and
        gx_python_transform (real child identity + auto-granted back to parent), while refusing mutations
        and terminal tools and charging zero extra api_calls.
        """
        study = _open_wave25_study(self)
        cif_ref, txt_ref = study.materials[0], study.materials[1]
        lead = study.lead

        # Register verified direct native child thread under Run Lead
        child_tid = "thr_native_child_1"
        child_turn = "turn_native_child_1"
        lead_root = study.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (lead.thread,)).fetchone()
        with store.transaction(study.conn):
            study.conn.execute(
                "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified) "
                "VALUES(?,?,?,?,?,1)",
                (child_tid, study.run_id, lead.thread, lead.thread, lead.turn),
            )
        study.roots._child_turns[child_tid] = child_turn
        study.roots.active_turns[lead.thread] = lead.turn
        pool_id = study.roots._pool_for_row(dict(lead_root))

        parent_budget_ref = budgets.budget_for(study.conn, run_id=study.run_id)
        api_calls_before = budgets.state(study.conn, parent_budget_ref)["spent"].get("api_calls", 0)

        def child_call(tool, arguments, call_id):
            return study.roots._call(
                {
                    "threadId": child_tid,
                    "turnId": child_turn,
                    "callId": call_id,
                    "tool": tool,
                    "arguments": arguments,
                },
                pool_id=pool_id,
            )

        # 1) gx_read_artifact
        art_out = child_call("gx_read_artifact", {"ref": cif_ref}, "c-read-art")
        self.assertIn("data_TEST1", art_out.get("text", "") + str(art_out))

        # 2) gx_query_catalog (read-only succeeds without recording any new survey event, mutation refused!)
        survey_before = study.conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND kind='research.catalog.surveyed'",
            (study.run_id,),
        ).fetchone()[0]
        cat_out = child_call("gx_query_catalog", {"kind": "all", "query": "MSA", "limit": 5}, "c-cat-ro")
        self.assertGreater(cat_out["total"], 0)
        self.assertEqual(
            study.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='research.catalog.surveyed'", (study.run_id,)).fetchone()[0],
            survey_before,
        )
        for bad_key, bad_val in (
            ("working_plan", [{"kind": "defer", "targets": ["macrocycle_design"]}]),
            ("pi_method_scope", []),
            ("pi_quantities", []),
        ):
            with self.assertRaises(ScopeDenied) as ro_err:
                child_call("gx_query_catalog", {"kind": "all", bad_key: bad_val}, f"c-cat-mut-{bad_key}")
            self.assertEqual(ro_err.exception.details.get("reason"), "subagent_readonly_catalog")

        # 3) gx_task_context (read-only)
        ctx_out = child_call("gx_task_context", {}, "c-ctx")
        self.assertEqual(ctx_out["run_id"], study.run_id)
        self.assertIn("current_budget", ctx_out)

        # 4) gx_read_source (parent-visible .txt succeeds with real child principal; invisible source refused!)
        src_list = child_call("gx_read_source", {"source_ref": txt_ref}, "c-src-list")
        self.assertTrue(src_list["segments"])
        seg_id = src_list["segments"][0]["segment_id"]
        src_seg = child_call("gx_read_source", {"source_ref": txt_ref, "segment_id": seg_id}, "c-src-seg")
        self.assertEqual(src_seg["principal"], child_tid)
        with self.assertRaises(ScopeDenied):
            child_call("gx_read_source", {"source_ref": "gxa_invisible_secret"}, "c-src-denied")

        # 5) gx_python_transform (real child identity + auto-granted back to parent for immediate use!)
        xf_out = child_call(
            python_transform.TOOL_NAME,
            {
                "inputs": [cif_ref],
                "output_filename": "child_req.json",
                "code": (
                    "import json\n"
                    "open(OUTPUT_PATH,'w').write(json.dumps({'dialect':'alphafold3','version':1,"
                    "'name':'child','modelSeeds':[1],'sequences':[{'protein':{'id':'A','sequence':'MAGSTVLI'}}]}))\n"
                ),
            },
            "c-xform",
        )
        self.assertEqual(xf_out["actor_kind"], "native_subagent")
        self.assertEqual(xf_out["thread_id"], child_tid)
        self.assertEqual(xf_out["parent_thread_id"], lead.thread)
        child_art_ref = xf_out["artifact_ref"]
        # Persisted in p0_derived_transforms with real child_tid
        tr = python_transform.transform_record(study.conn, study.run_id, child_art_ref)
        self.assertEqual(tr["thread_id"], child_tid)
        # Immediately readable and usable by parent Run Lead in the SAME turn!
        parent_read = study.roots._read_artifact(dict(lead_root), {"ref": child_art_ref})
        self.assertIn("alphafold3", str(parent_read))
        parent_dispatch = study.call(
            lead, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Use artifact produced by direct same-pool native subagent in same turn.",
                    "ops": [{
                        "op": "add_node",
                        "capability": "af3-msa-template-search@1",
                        "inputs": [child_art_ref],
                        "question": "Run MSA on child-transformed request.",
                    }],
                }
            },
            "lead-uses-child-xform",
        )
        self.assertEqual(parent_dispatch["task_status"], "ACCEPTED")

        # 6) Strictly refuse terminal/graph-mutating tools from subagent
        for forbidden_tool in (
            v6_native.DECIDE, v6_native.CLOSE, v62_native.REPORT,
            v62_native.OPEN, module_guidance.REPLY_TOOL, module_guidance.REQUEST_TOOL,
        ):
            with self.assertRaises(ScopeDenied):
                child_call(forbidden_tool, {}, f"c-forbid-{forbidden_tool}")

        # 7) Zero extra api_calls charged directly by subagent tool calls
        api_calls_after = budgets.state(study.conn, parent_budget_ref)["spent"].get("api_calls", 0)
        self.assertEqual(api_calls_after, api_calls_before)

    def test_11_multi_round_needs_guidance_same_thread_fallback_and_finalized_successor_zero_amnesia(self):
        """Behavior 4 (Wave 2.5+) + multi-round depth:
        1) Same OPEN module conducts N >= 2 rounds of needs_guidance <-> gx_reply_module on the EXACT SAME
           thread_id (resumed_same_thread) before submitting its final COMPLETE report;
        2) Finalized module refuses gx_reply_module and points to gx_open_module(report_ref);
           successor inherits predecessor_handoff with prior_guidance_rounds == 2 and same-pool affinity;
        3) Unrecoverable thread falls back cleanly on the same pool (fallback_successor_thread + fallback_reason).
        """
        study = _open_wave25_study(self)
        cif_ref, txt_ref = study.materials[0], study.materials[1]

        # Open a module with ONLY cif_ref initially (txt_ref will be attached during guidance!)
        opened = _open_adhoc_module(
            study, "multi-round-mod", inputs=[cif_ref],
            sub_budget={"api_calls": 10, "worker_tasks": 2},  # small worker_tasks proves guidance doesn't starve N>=2 rounds!
        )
        mid = opened["module_instance_id"]
        scope = opened["scope"]
        mod_budget_ref = opened["budget_ref"]

        # Bind initial module actor (Round 0)
        w0 = study.next_actor(scope)
        orig_thread = w0.thread
        orig_root = dict(study.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (orig_thread,)).fetchone())
        orig_pool = study.roots._pool_for_row(orig_root)
        self.assertIn(module_guidance.REQUEST_TOOL, study.brief(w0)["allowed_tools"])

        # ---- Guidance Round 1: module pauses OPEN ----
        g1 = study.call(
            w0, module_guidance.REQUEST_TOOL,
            {
                "reason": "Round 1: need full sequence record to resolve signal peptide boundary.",
                "options": ["Provide UniProt record", "Use mature structure chain only"],
                "artifact_refs": [cif_ref],
                "operation_key": "guid-r1",
            },
            "call-guid-r1",
        )
        self.assertEqual(g1["status"], "needs_guidance")
        self.assertEqual(g1["round_index"], 1)
        # Module remains OPEN, budget remains open (not closed/settled), advance does NOT auto-burn or emit PARTIAL!
        self.assertEqual(
            study.conn.execute("SELECT status FROM v62_modules WHERE module_instance_id=?", (mid,)).fetchone()[0],
            "OPEN",
        )
        self.assertFalse(v62_modules.advance(study.conn, study.run_id))
        self.assertEqual(
            study.conn.execute("SELECT COUNT(*) FROM v62_module_reports WHERE module_instance_id=?", (mid,)).fetchone()[0],
            0,
        )
        self.assertIsNotNone(budgets.state(study.conn, mod_budget_ref))

        # Run Lead sees pending_guidance_requests and replies with txt_ref attachment!
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "lead-pass-0")
        lead1 = study.next_actor("run")
        lead1_brief = study.brief(lead1)
        self.assertEqual(len(lead1_brief.get("pending_guidance_requests", [])), 1)
        self.assertEqual(lead1_brief["pending_guidance_requests"][0]["round_index"], 1)
        r1 = study.call(
            lead1, module_guidance.REPLY_TOOL,
            {
                "module_instance_id": mid,
                "message": "Round 1 guidance: attached UniProt record; compare against mature chain A.",
                "attachment_refs": [txt_ref],
                "operation_key": "reply-r1",
            },
            "call-reply-r1",
        )
        self.assertEqual(r1["status"], "REPLIED")
        self.assertEqual(r1["round_index"], 1)
        self.assertEqual(r1["resume_thread_id"], orig_thread)
        cont_task_1 = r1["continuation_task_id"]

        # Helper to drive real Roots.dispatch() + real RootDelivery.deliver() verifying SAME thread_id!
        resumed_calls = []
        turn_seq = [0]

        def fake_resume(tid, *, meter_only=False):
            if tid not in study.roots.loaded:
                resumed_calls.append(tid)
                study.roots.loaded.add(tid)

        def fake_request(method, params, **_kw):
            tid = params["threadId"]
            if method == "thread/read":
                return {"thread": {"id": tid, "status": {"type": "idle"}}}
            if method == "turn/start":
                turn_seq[0] += 1
                turn_id = f"turn_guid_{turn_seq[0]}"
                study.roots.active_turns[tid] = turn_id
                return {"turn": {"id": turn_id}}
            raise AssertionError(f"unexpected rpc {method}")

        study.roots.loaded.discard(orig_thread)
        # Before prior turn finishes, RootDelivery raises HoldActive (Driver catches & retries cleanly!)
        with patch.object(study.roots, "_resume", side_effect=fake_resume), \
             patch.object(study.roots, "_request", side_effect=fake_request):
            with self.assertRaises(HoldActive):
                study.roots.dispatch(cont_task_1)
        # Once Codex emits turn/completed on Round 0, retry of dispatch succeeds on EXACT SAME orig_thread!
        _complete_turn(study.roots, orig_thread, w0.turn, 100)
        with patch.object(study.roots, "_resume", side_effect=fake_resume), \
             patch.object(study.roots, "_request", side_effect=fake_request):
            disp1 = study.roots.dispatch(cont_task_1)
        self.assertEqual(disp1["thread_id"], orig_thread)
        self.assertEqual(resumed_calls, [orig_thread])
        grow1 = study.conn.execute("SELECT * FROM p0_module_guidance WHERE guidance_id=?", (g1["guidance_id"],)).fetchone()
        self.assertEqual(grow1["continuation_mode"], "resumed_same_thread")
        self.assertEqual(grow1["resumed_thread_id"], orig_thread)

        # Verify module now sees txt_ref and guidance_history on the EXACT SAME thread!
        w1 = SimpleNamespace(
            task_id=cont_task_1,
            lease_id=disp1["lease_id"],
            thread=orig_thread,
            turn=disp1["turn_id"],
            scope=scope,
        )
        w1_brief = v6_native.brief(study.roots._binding(orig_thread))
        self.assertIn(txt_ref, w1_brief["evidence_refs"])
        self.assertEqual(w1_brief["latest_guidance_reply"]["message"], "Round 1 guidance: attached UniProt record; compare against mature chain A.")

        # ---- Guidance Round 2 on the EXACT SAME thread_id! ----
        g2 = study.call(
            w1, module_guidance.REQUEST_TOOL,
            {
                "reason": "Round 2: confirmed 27-aa signal peptide delta; confirm whether to lock mature numbering.",
                "options": ["Lock mature PDB numbering", "Use UniProt numbering"],
                "operation_key": "guid-r2",
            },
            "call-guid-r2",
        )
        self.assertEqual(g2["round_index"], 2)
        self.assertEqual(g2["requester_thread_id"], orig_thread)

        study.call(lead1, v6_native.DECIDE, {"decision": draft()}, "lead-pass-1")
        lead2 = study.next_actor("run")
        self.assertEqual(lead2_brief := study.brief(lead2), lead2_brief)
        self.assertEqual(lead2_brief["pending_guidance_requests"][0]["round_index"], 2)
        r2 = study.call(
            lead2, module_guidance.REPLY_TOOL,
            {
                "module_instance_id": mid,
                "message": "Round 2 guidance: lock mature PDB chain A numbering and submit COMPLETE report.",
                "operation_key": "reply-r2",
            },
            "call-reply-r2",
        )
        self.assertEqual(r2["round_index"], 2)
        cont_task_2 = r2["continuation_task_id"]

        _complete_turn(study.roots, orig_thread, w1.turn, 200)
        study.roots.loaded.discard(orig_thread)
        with patch.object(study.roots, "_resume", side_effect=fake_resume), \
             patch.object(study.roots, "_request", side_effect=fake_request):
            disp2 = study.roots.dispatch(cont_task_2)
        self.assertEqual(disp2["thread_id"], orig_thread)
        self.assertEqual(resumed_calls, [orig_thread, orig_thread])
        grow2 = study.conn.execute("SELECT * FROM p0_module_guidance WHERE guidance_id=?", (g2["guidance_id"],)).fetchone()
        self.assertEqual(grow2["continuation_mode"], "resumed_same_thread")
        self.assertEqual(grow2["resumed_thread_id"], orig_thread)

        # ---- Final COMPLETE report on the EXACT SAME thread_id after 2 full guidance rounds! ----
        w2 = SimpleNamespace(
            task_id=cont_task_2,
            lease_id=disp2["lease_id"],
            thread=orig_thread,
            turn=disp2["turn_id"],
            scope=scope,
        )
        study.call(w2, "gx_read_artifact", {"ref": txt_ref}, "w2-read-txt")
        final_rep = study.call(
            w2, v62_native.REPORT,
            {
                "operation_key": "final-after-2-rounds",
                "status": "COMPLETE",
                "findings": [{
                    "text": "Confirmed mature PDB chain A numbering after two guidance rounds.",
                    "source_refs": [txt_ref],
                    "kind": "observation",
                }],
                "artifact_refs": [txt_ref],
                "gaps": [],
                "next_steps": ["Proceed to design."],
            },
            "call-final-rep",
        )
        self.assertEqual(final_rep["status"], "COMPLETE")

        # ---- Finalized module refuses gx_reply_module and guides successor gx_open_module ----
        study.call(lead2, v6_native.DECIDE, {"decision": draft()}, "lead-pass-2")
        lead3 = study.next_actor("run")
        with self.assertRaises(ScopeDenied) as fin_err:
            study.call(
                lead3, module_guidance.REPLY_TOOL,
                {"module_instance_id": mid, "message": "Try replying to finalized module."},
                "reply-finalized",
            )
        self.assertEqual(fin_err.exception.details["reason"], "module_already_finalized")
        self.assertEqual(fin_err.exception.details["report_ref"], final_rep["report_ref"])
        self.assertEqual(fin_err.exception.details["suggested_tool"], "gx_open_module")

        # Successor module opened citing predecessor_module_instance_id / report_ref inherits context + same-pool affinity!
        succ_args = {
            "module_id": "ad_hoc",
            "module_version": "1",
            "focus": "Follow-up task building on finalized module report.",
            "expected_delivery": "Follow-up report with zero amnesia.",
            "round": 2,
            "input_refs": [final_rep["report_ref"]],
            "capabilities": [],
            "sub_budget": {"api_calls": 6, "worker_tasks": 4},
            "operation_key": "successor-followup",
            "predecessor_module_instance_id": mid,
        }
        succ = study.call(lead3, v62_native.OPEN, succ_args, "open-successor")
        succ_actor = study.next_actor(succ["scope"])
        succ_brief = study.brief(succ_actor)
        self.assertTrue(succ_brief.get("predecessor_handoff"))
        pred_h = succ_brief["predecessor_handoff"][0]
        self.assertEqual(pred_h["predecessor_module_instance_id"], mid)
        self.assertEqual(pred_h["report_ref"], final_rep["report_ref"])
        self.assertEqual(pred_h["prior_guidance_rounds"], 2)
        self.assertEqual(succ["seat_spec"]["pool_id"], orig_pool)

        # ---- Unrecoverable thread fallback records fallback_successor_thread + fallback_reason on same pool ----
        g_fb = study.call(
            succ_actor, module_guidance.REQUEST_TOOL,
            {"reason": "Need fallback test confirmation.", "operation_key": "guid-fb"},
            "call-guid-fb",
        )
        fb_orig_tid = succ_actor.thread
        study.call(lead3, v6_native.DECIDE, {"decision": draft()}, "lead-pass-3")
        lead4 = study.next_actor("run")
        r_fb = study.call(
            lead4, module_guidance.REPLY_TOOL,
            {"module_instance_id": succ["module_instance_id"], "message": "Continue via fallback if host lost thread."},
            "call-reply-fb",
        )

        def fail_resume_once(tid, *, meter_only=False):
            if tid == fb_orig_tid:
                raise AppServerResponseError(
                    ReceivedMessage(1, {"id": 1, "error": {"code": -32600, "message": f"thread not found: {tid}"}})
                )
            study.roots.loaded.add(tid)

        def fake_request_pool(pid, method, params):
            if method == "thread/start":
                new_tid = "thr_fallback_same_pool_1"
                return {
                    "thread": {"id": new_tid, "cwd": params["cwd"], "environments": []},
                    "modelProvider": params["modelProvider"],
                    "model": params["model"],
                    "reasoningEffort": params["config"]["model_reasoning_effort"],
                    "approvalPolicy": "never",
                    "sandbox": {"type": "readOnly", "networkAccess": False},
                }
            raise AssertionError(f"unexpected rpc {method}")

        _complete_turn(study.roots, fb_orig_tid, succ_actor.turn, 100)
        with patch.object(study.roots, "_resume", side_effect=fail_resume_once), \
             patch.object(study.roots, "_request_pool", side_effect=fake_request_pool), \
             patch.object(study.roots, "_request", side_effect=fake_request), \
             patch.object(study.roots, "_admit_creation", return_value=True):
            disp_fb = study.roots.dispatch(r_fb["continuation_task_id"])
        self.assertEqual(disp_fb["thread_id"], "thr_fallback_same_pool_1")
        self.assertNotEqual(disp_fb["thread_id"], fb_orig_tid)
        fb_row = study.conn.execute("SELECT * FROM p0_module_guidance WHERE guidance_id=?", (g_fb["guidance_id"],)).fetchone()
        self.assertEqual(fb_row["continuation_mode"], "fallback_successor_thread")
        self.assertIn("thread not found", fb_row["fallback_reason"])
        self.assertEqual(fb_row["resumed_thread_id"], "thr_fallback_same_pool_1")
        fb_brief = v6_native.brief(study.roots._binding("thr_fallback_same_pool_1"))
        self.assertEqual(fb_brief["guidance_fallback_context"]["continuation_mode"], "fallback_successor_thread")
        self.assertEqual(fb_brief["guidance_fallback_context"]["original_thread_id"], fb_orig_tid)

    def test_12_multi_turn_main_dialogue_supplement_then_redirect_across_controller_restart_with_independent_branch(self):
        """User-requested end-to-end regression:
        While Sub-seat A awaits Lead guidance (needs_guidance), PI sends two consecutive Main turns
        ('supplement material' -> controller cold restart -> 'redirect direction'):
        - Same Run receives both messages, consumes each exactly once;
        - Independent ready Branch B runs & settles without waiting on Sub-seat A or Main dialogue;
        - Lead wakes after restart with BOTH latest supplement and redirected instruction;
        - Sub-seat A resumes on its original thread_id with updated guidance & attachment and completes.
        """
        from acceptance.v622.test_close import CloseStudy
        import subprocess

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cif_path = work / "6EQE.cif"
        cif_path.write_text(REAL_6EQE_CIF.read_text(encoding="utf-8"), encoding="utf-8")
        cfg = work / "grant.json"
        cfg.write_text(json.dumps({
            "research_effort": "deep",
            "input_files": [{"path": str(cif_path), "role": "structure"}],
            "capabilities": ["deposited-polymer-record-qc@1"],
            "run_budget": {
                "api_calls": 80, "tokens": 200000, "worker_tasks": 80,
                "cpu_seconds": 60000, "job_submissions": 30,
                "gpu_jobs": 2, "gpu_minutes": 40, "wall_hours": 8,
            },
            "workspace_budget": {
                "api_calls": 160, "tokens": 400000, "worker_tasks": 160,
                "cpu_seconds": 120000, "job_submissions": 60,
                "gpu_jobs": 4, "gpu_minutes": 80, "wall_hours": 16,
            },
            "turn_token_budget": 1000,
        }), encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work / "state"),
                "--run-key", "restart-dialogue-ut",
                "--goal", "Investigate target structure while handling live PI supplements and redirections.",
                "--goal-config", str(cfg),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)

        # ---- Phase 1 (Before Controller Restart) ----
        with CloseStudy(work, reopen=True) as s1:
            _register_test_envs(s1.conn)
            run_id = s1.run_id
            cif_ref = s1.materials[0]
            lead = s1.next_actor("run")

            # Open Sub-seat A (waiting on guidance) AND dispatch Independent Ready Branch B (fixture-grid@1)!
            mod_a = s1.call(
                lead, v62_native.OPEN,
                {
                    "module_id": "ad_hoc", "module_version": "1",
                    "focus": "Sub-seat A waiting on PI supplement & direction.",
                    "expected_delivery": "Deliver updated analysis.",
                    "round": 1, "input_refs": [cif_ref], "capabilities": [],
                    "sub_budget": {"api_calls": 8, "worker_tasks": 4},
                    "operation_key": "subseat-a",
                },
                "open-a",
            )
            mid_a = mod_a["module_instance_id"]
            scope_a = mod_a["scope"]

            branch_b_dec = s1.call(
                lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Dispatch independent ready Branch B CPU job alongside Sub-seat A.",
                        "ops": [{
                            "op": "add_node",
                            "node": "local:indep_b",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [cif_ref],
                            "parameters": {},
                            "question": "Independent ready computation on Branch B.",
                        }],
                    }
                },
                "dispatch-branch-b",
            )
            node_b_id = branch_b_dec["aliases"]["local:indep_b"]

            # Sub-seat A requests guidance and pauses OPEN!
            w_a = s1.next_actor(scope_a)
            orig_thread_a = w_a.thread
            g_a = s1.call(
                w_a, module_guidance.REQUEST_TOOL,
                {"reason": "Awaiting PI supplemental data and confirmed design direction.", "operation_key": "guid-a-1"},
                "call-guid-a-1",
            )
            self.assertEqual(g_a["status"], "needs_guidance")

            # Main Turn 1: PI supplies supplemental material ("補材料") via official local intent ingress
            msg1_res = intent._apply_local(
                s1.conn, run_id, "pi-msg-1-supplement",
                {"kind": "supplement", "text": "Supplement material: catalytic triad S160-D206-H237 must remain unoccluded."},
            )
            self.assertEqual(msg1_res["status"], "supplement_registered")
            supp_ref = msg1_res["artifact_ref"]
            # Replay of msg1 is idempotent (consumed exactly once!)
            self.assertEqual(
                intent._apply_local(
                    s1.conn, run_id, "pi-msg-1-supplement",
                    {"kind": "supplement", "text": "Supplement material: catalytic triad S160-D206-H237 must remain unoccluded."},
                ),
                msg1_res,
            )

            # Verify Independent Ready Branch B executes and SUCCEEDS without waiting for Sub-seat A or Lead!
            settled_b = s1.settle(node_b_id)
            self.assertEqual(settled_b["status"], "SUCCEEDED")
            self.assertEqual(
                s1.conn.execute("SELECT status FROM v62_modules WHERE module_instance_id=?", (mid_a,)).fetchone()[0],
                "OPEN",
            )
            # Settle Sub-seat A's guidance-request turn (Codex turn/completed) and execute official stop (pause)!
            _complete_turn(s1.roots, orig_thread_a, w_a.turn, 100)
            orch_service.run_control(
                p0_driver.context(s1.conn),
                {"run_id": run_id, "action": "pause", "reason": "operator_cold_restart_test", "idempotency_key": "stop-mid-dialogue"},
            )
            self.assertEqual(s1.conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()[0], "PAUSED")

        # ---- Phase 2 (Cold Controller Restart + Official Resume — fresh SQLite + fresh Roots!) ----
        with CloseStudy(work, reopen=True) as s2:
            self.assertEqual(s2.run_id, run_id)
            orch_service.run_control(
                p0_driver.context(s2.conn),
                {"run_id": run_id, "action": "continue", "reason": "operator_cold_resume_test", "idempotency_key": "resume-mid-dialogue"},
            )
            self.assertEqual(s2.conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()[0], "ACTIVE")
            # Confirm Sub-seat A guidance request survived cold restart!
            open_reqs = module_guidance.open_requests(s2.conn, run_id)
            self.assertEqual(len(open_reqs), 1)
            self.assertEqual(open_reqs[0]["module_instance_id"], mid_a)
            self.assertEqual(open_reqs[0]["requester_thread_id"], orig_thread_a)

            # Main Turn 2 (after restart): PI redirects direction ("更正方向") via official conversation + feedback!
            redirect_text = "Direction correction: prioritize anchor site >12 A away from S160 catalytic triad."
            conversation.send(s2.conn, run_id, redirect_text, "pi-msg-2-redirect")
            fb = research_dialogue.add_feedback(
                s2.conn, run_id, "pi-msg-2-redirect", goal_version=1, scope="run", text=redirect_text,
            )
            # Replay of msg2 is idempotent (consumed exactly once!)
            self.assertEqual(
                research_dialogue.add_feedback(
                    s2.conn, run_id, "pi-msg-2-redirect", goal_version=1, scope="run", text=redirect_text,
                ),
                fb,
            )

            # Confirm BOTH PI messages are durably persisted on the SAME Run, exactly once each!
            self.assertEqual(
                s2.conn.execute("SELECT COUNT(*) FROM p0_human_inputs WHERE run_id=? AND message_id='pi-msg-1-supplement' AND consumed_at IS NOT NULL", (run_id,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                s2.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='research.pi.feedback'", (run_id,)).fetchone()[0],
                1,
            )

            # Lead wakes after restart seeing: Branch B result + Supplement material + Redirect feedback + Sub-seat A guidance request!
            lead_after = s2.next_actor("run")
            brief_after = s2.brief(lead_after)
            self.assertIn(supp_ref, brief_after["evidence_refs"])
            self.assertTrue(any(d.get("text") == redirect_text for d in brief_after.get("pi_dialogue", [])))
            self.assertEqual(len(brief_after.get("pending_guidance_requests", [])), 1)

            # Lead replies to Sub-seat A with updated direction + supplemental artifact, and disposes PI feedback!
            reply_a = s2.call(
                lead_after, module_guidance.REPLY_TOOL,
                {
                    "module_instance_id": mid_a,
                    "message": f"Updated direction from PI: {redirect_text} Use attached supplement {supp_ref}.",
                    "attachment_refs": [supp_ref],
                    "operation_key": "reply-a-redirected",
                },
                "lead-reply-a",
            )
            self.assertEqual(reply_a["resume_thread_id"], orig_thread_a)
            lead_dec = s2.call(
                lead_after, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Adopted PI supplement and direction correction and forwarded to Sub-seat A.",
                        "evidence_refs": [supp_ref],
                        "ops": [],
                        "pi_dispositions": [{
                            "feedback_id": fb["feedback_id"],
                            "outcome": "adopt",
                            "reason": "Forwarded updated >12 A anchor requirement and supplement to Sub-seat A.",
                        }],
                    }
                },
                "lead-adopt-redirect",
            )
            self.assertEqual(lead_dec["task_status"], "ACCEPTED")

            # Dispatch Sub-seat A continuation on its ORIGINAL thread_id after cold restart via real RootDelivery!
            def fake_resume(tid, *, meter_only=False):
                s2.roots.loaded.add(tid)

            def fake_request(method, params, **_kw):
                tid = params["threadId"]
                if method == "thread/read":
                    return {"thread": {"id": tid, "status": {"type": "idle"}}}
                if method == "turn/start":
                    turn_id = "turn_restart_a_2"
                    s2.roots.active_turns[tid] = turn_id
                    return {"turn": {"id": turn_id}}
                raise AssertionError(f"unexpected rpc {method}")

            with patch.object(s2.roots, "_resume", side_effect=fake_resume), \
                 patch.object(s2.roots, "_request", side_effect=fake_request):
                disp_a = s2.roots.dispatch(reply_a["continuation_task_id"])
            self.assertEqual(disp_a["thread_id"], orig_thread_a)

            w_a2 = SimpleNamespace(
                task_id=reply_a["continuation_task_id"],
                lease_id=disp_a["lease_id"],
                thread=orig_thread_a,
                turn=disp_a["turn_id"],
                scope=scope_a,
            )
            w_a2_brief = v6_native.brief(s2.roots._binding(orig_thread_a))
            self.assertIn(supp_ref, w_a2_brief["evidence_refs"])
            self.assertIn(">12 A", w_a2_brief["latest_guidance_reply"]["message"])

            # Sub-seat A reads the attached supplement and finishes with a COMPLETE report!
            s2.call(w_a2, "gx_read_artifact", {"ref": supp_ref}, "a-read-supp")
            rep_a = s2.call(
                w_a2, v62_native.REPORT,
                {
                    "operation_key": "rep-a-complete",
                    "status": "COMPLETE",
                    "findings": [{
                        "text": "Incorporated PI supplement and redirected distal anchor requirement cleanly.",
                        "source_refs": [supp_ref],
                        "kind": "observation",
                    }],
                    "artifact_refs": [supp_ref],
                    "gaps": [],
                    "next_steps": ["Proceed under corrected anchor constraint."],
                },
                "a-submit-complete",
            )
            self.assertEqual(rep_a["status"], "COMPLETE")

    def test_13_plain_chinese_goal_capability_summary_zero_catalog_query_dispatch_playbook_recipe_and_pi_narrowing(self):
        """Amendment A.4 deterministic acceptance:
        1) Plain Chinese Goal with NO pre-filled capability_collections/capabilities/capability_options:
           Run Lead receives compact (~1-1.5 KB) capability_summary distinguishing installed, discoverable,
           authorized, dependency_ready, knowledge_skills, reference_only, and compatible_recipes,
           plus passive ledger flags shown_in_brief=True and queried_explicitly=False;
        2) With ZERO manual gx_query_catalog calls, Run Lead directly single-step dispatches an authorized &
           dependency-ready method via add_node (even if folded out of top_ready_methods!) and settles it;
        3) Playbooks (knowledge_only) are readable via gx_query_catalog and not mixed into compute nodes;
        4) Compatible saved Recipe expands cleanly via gx_instantiate_recipe on a fresh plain Chinese Run
           (whose methods are authorized selectable options, not pre-enabled) and is discoverable by sub-seats;
        5) PI explicit capabilities: [] or disabled_capabilities strictly restricts authorization (never expanded).
        """
        from acceptance.v622.test_close import CloseStudy
        import subprocess

        work1 = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cif_path = work1 / "6EQE.cif"
        cif_path.write_text(REAL_6EQE_CIF.read_text(encoding="utf-8"), encoding="utf-8")
        # Plain Chinese Goal with NO capability_collections / capabilities / capability_options!
        cfg1 = work1 / "grant.json"
        cfg1.write_text(json.dumps({
            "research_effort": "deep",
            "input_files": [{"path": str(cif_path), "role": "structure"}],
            "run_budget": {
                "api_calls": 60, "tokens": 200000, "worker_tasks": 60,
                "cpu_seconds": 60000, "job_submissions": 20,
                "gpu_jobs": 2, "gpu_minutes": 40, "wall_hours": 4,
            },
            "workspace_budget": {
                "api_calls": 120, "tokens": 400000, "worker_tasks": 120,
                "cpu_seconds": 120000, "job_submissions": 40,
                "gpu_jobs": 4, "gpu_minutes": 80, "wall_hours": 8,
            },
            "turn_token_budget": 1000,
        }), encoding="utf-8")
        proc1 = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work1 / "state"),
                "--run-key", "plain-zh-zero-survey-ut",
                "--goal", "請分析提供的 6EQE 結構鏈幾何並評估環肽錨定可行性。",
                "--goal-config", str(cfg1),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc1.returncode, 75, proc1.stdout + proc1.stderr)

        with CloseStudy(work1, reopen=True) as s1:
            _register_test_envs(s1.conn)
            lead = s1.next_actor("run")
            brief = s1.brief(lead)

            # 1) Compact capability_summary present, <= 1536 canonical_json UTF-8 bytes, with 4 distinct status counts!
            cs = brief.get("capability_summary")
            self.assertIsInstance(cs, dict)
            self.assertLessEqual(capability_summary._byte_size(cs), 1536)
            counts = cs["counts"]
            for key in ("installed", "discoverable", "authorized", "dependency_ready", "knowledge_skills", "reference_only", "compatible_recipes"):
                self.assertIn(key, counts)
            self.assertGreater(counts["installed"], 0)
            self.assertGreater(counts["authorized"], 0)
            self.assertGreater(counts["dependency_ready"], 0)
            self.assertTrue(cs["folding_non_blocking"])
            # Passive visibility ledger: shown_in_brief=True, queried_explicitly=False
            self.assertTrue(brief["catalog_discovery"].get("shown_in_brief"))
            self.assertFalse(brief["catalog_discovery"].get("queried_explicitly"))
            ledger_before = capability_summary.visibility_ledger(s1.conn, s1.run_id)
            self.assertTrue(ledger_before["shown_in_brief"])
            self.assertFalse(ledger_before["queried_explicitly"])

            # 2) ZERO calls to gx_query_catalog -> directly single-step add_node an authorized ready method!
            #    Pick deposited-polymer-record-qc@1 (pure CPU, ready, authorized under default site access)
            dec = s1.call(
                lead, v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Dispatch deposited-polymer-record-qc@1 directly without calling gx_query_catalog first.",
                        "ops": [{
                            "op": "add_node",
                            "node": "local:geom_direct",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [s1.materials[0]],
                            "parameters": {},
                            "question": "Measure chain geometry directly on 6EQE.",
                        }],
                    }
                },
                "direct-zero-survey-dispatch",
            )
            self.assertEqual(dec["task_status"], "ACCEPTED")
            self.assertIn("deposited-polymer-record-qc@1", dec.get("atomic_selections", []))
            self.assertEqual(
                s1.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='research.catalog.surveyed'", (s1.run_id,)).fetchone()[0],
                0,
            )
            node_id = dec["aliases"]["local:geom_direct"]
            settled = s1.settle(node_id)
            self.assertEqual(settled["status"], "SUCCEEDED")

            # 3) Playbook / knowledge card is readable via gx_query_catalog and never mixed into compute methods
            lead2 = s1.next_actor("run")
            skills_res = s1.call(lead2, v62_native.QUERY, {"kind": "skill", "limit": 10}, "read-skills")
            self.assertGreater(skills_res["total"], 0)
            skill_ref = skills_res["items"][0]["reference"]
            skill_detail = s1.call(lead2, v62_native.QUERY, {"kind": "skill", "reference": skill_ref}, "read-skill-detail")
            self.assertEqual(skill_detail["kind"], "skill")
            self.assertFalse(skill_detail.get("execution_granted"))
            # Passive ledger now reflects queried_explicitly=True
            self.assertTrue(capability_summary.visibility_ledger(s1.conn, s1.run_id)["queried_explicitly"])

            # 4) Save working Recipe and verify gx_instantiate_recipe expands on a fresh plain Chinese Run
            #    AND a sub-seat can discover shareable workspace recipes (suggest_to_lead_for_gx_instantiate_recipe)!
            saved_rec = s1.call(
                lead2, v6_recipes.SAVE,
                {
                    "recipe_id": "geom-check-zh",
                    "version": "1",
                    "title": "6EQE 結構鏈幾何快速核查配方",
                    "units": "Angstrom and residue count",
                    "id_alignment": "mmCIF chain and residue identifiers",
                    "missing_values": "Reported explicitly in JSON output",
                    "inputs": [{"name": "structure", "artifact_ref": s1.materials[0]}],
                    "nodes": [{"slot": "geom", "node_id": node_id}],
                },
                "save-geom-recipe",
            )
            self.assertEqual(saved_rec["reference"], "geom-check-zh@1")

            # Open a strictly scoped module sub-seat (method_choices=[]) and verify its capability_summary
            # NEVER leaks Run Lead's 80+ methods while still seeing shareable workspace recipes!
            mod = s1.call(
                lead2, v62_native.OPEN,
                {
                    "module_id": "ad_hoc", "module_version": "1",
                    "focus": "Check scoped summary and shareable recipe discovery.",
                    "expected_delivery": "Report.",
                    "round": 1, "input_refs": [s1.materials[0]], "capabilities": [],
                    "method_choices": [],
                    "sub_budget": {"api_calls": 6, "worker_tasks": 4},
                    "operation_key": "mod-scoped-summary",
                },
                "open-mod-scoped",
            )
            w_mod = s1.next_actor(mod["scope"])
            mod_brief = s1.brief(w_mod)
            mod_cs = mod_brief.get("capability_summary")
            self.assertIsInstance(mod_cs, dict)
            self.assertEqual(mod_cs["scope"], mod["scope"])
            # Sub-seat has 0 delegated compute capabilities (never leaks Run Lead's 60+ methods!)
            self.assertEqual(mod_cs["counts"]["authorized"], 0)
            self.assertGreaterEqual(mod_cs["counts"]["compatible_recipes"], 1)
            self.assertEqual(mod_cs["entries"]["recipes"], "suggest_to_lead_for_gx_instantiate_recipe")

            # Start a SECOND fresh plain Chinese Run in the SAME workspace DB so it shares v6_saved_recipes,
            # with ZERO pre-enabled capabilities (all methods live in capability_options), and instantiate recipe!
            s2_spec = {
                "project": "gx-research",
                "mode": "goal",
                "objective": "請分析提供的 6EQE 結構鏈幾何並評估環肽錨定可行性。",
                "research_effort": "deep",
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "harness_policy": harness_policy.VERSION,
                "method_scope_policy": pi_method_scope.POLICY_WORKING_PLAN,
                "input_files": [{"path": str(cif_path), "role": "structure"}],
                "run_budget": {
                    "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                    "cpu_seconds": 30000, "job_submissions": 10,
                    "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
                },
                "workspace_budget": {
                    "api_calls": 120, "tokens": 400000, "worker_tasks": 120,
                    "cpu_seconds": 120000, "job_submissions": 40,
                    "gpu_jobs": 4, "gpu_minutes": 80, "wall_hours": 8,
                },
                "turn_token_budget": 1000,
            }
            s2_started = v6_goal.start(s1.conn, s2_spec, run_key="plain-zh-recipe-target", current=None)
            s2_rid = s2_started["run_id"]
            s2_mat = json.loads(s1.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s2_rid,)).fetchone()[0])["files"][0]["artifact_ref"]
            s2_task = s1.conn.execute(
                "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                (s2_rid,),
            ).fetchone()[0]
            s2_snap = json.loads(
                s1.conn.execute(
                    "SELECT c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) WHERE t.task_id=?",
                    (s2_task,),
                ).fetchone()[0]
            )
            # Fresh plain Chinese Run's opening summary already sees the compatible saved recipe!
            self.assertGreaterEqual(s2_snap["capability_summary"]["counts"]["compatible_recipes"], 1)
            # And gx_instantiate_recipe succeeds directly even though deposited-polymer-record-qc@1 is in capability_options!
            inst = v6_recipes.instantiate(
                s1.conn,
                s2_rid,
                {
                    "recipe": saved_rec["reference"],
                    "digest": saved_rec["digest"],
                    "prefix": "r2",
                    "branch": "local:rec_b",
                    "inputs": {"structure": s2_mat},
                },
                visible_refs={s2_mat},
            )
            self.assertEqual(len(inst["ops"]), 1)
            self.assertEqual(inst["ops"][0]["capability"], "deposited-polymer-record-qc@1")

        # 5) PI explicit narrowing (capabilities: [] OR disabled_capabilities) in a fresh workspace is strictly respected!
        work_narrow = Path(self.enterContext(tempfile.TemporaryDirectory()))
        narrow_cfg = work_narrow / "grant.json"
        narrow_cfg.write_text(json.dumps({
            "research_effort": "deep",
            "capabilities": [],
            "input_files": [{"path": str(cif_path), "role": "structure"}],
            "run_budget": {
                "api_calls": 20, "tokens": 50000, "worker_tasks": 20,
                "cpu_seconds": 6000, "job_submissions": 5,
                "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1,
            },
            "workspace_budget": {
                "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                "cpu_seconds": 12000, "job_submissions": 10,
                "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
            },
            "turn_token_budget": 1000,
        }), encoding="utf-8")
        proc_narrow = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                "--state", str(work_narrow / "state"),
                "--run-key", "pi-narrow-empty-ut",
                "--goal", "Strictly narrowed PI run with explicit empty capability grant.",
                "--goal-config", str(narrow_cfg),
                "--timeout", "0.001",
            ],
            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc_narrow.returncode, 75, proc_narrow.stdout + proc_narrow.stderr)
        with closing(store.open_store(work_narrow / "state" / "gx.db")) as nconn:
            narrow_rid = nconn.execute("SELECT run_id FROM v6_goals LIMIT 1").fetchone()[0]
            narrow_snap = json.loads(
                nconn.execute(
                    "SELECT c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) "
                    "WHERE t.run_id=? AND t.scope='run' ORDER BY t.rowid DESC LIMIT 1",
                    (narrow_rid,),
                ).fetchone()[0]
            )
            # Explicit capabilities=[] must keep authorized == 0 and NEVER silently expand site access!
            self.assertEqual(narrow_snap["capability_summary"]["counts"]["authorized"], 0)
            self.assertEqual(narrow_snap["capability_summary"]["counts"]["dependency_ready"], 0)

    def test_14_optional_recycle_targetspec_v2_branch_isolation_and_reasoned_negative_closure(self):
        """Amendment B.1 deterministic acceptance:
        Tests BOTH scientific paths cleanly without over-defense:
        Path A) Evidence-based Recycle onto a new branch adopting TargetSpec v2 while Branch 1's
                results remain bound to TargetSpec v1 (zero retroactive tampering);
        Path B) Evidence-based reasoned negative conclusion directly closing the Run cleanly via
                gx_close_run even when >30% budget remains (recycle_option is strictly non-blocking!).
        """
        # ---- Path A: Recycle onto Branch 2 with TargetSpec v2 while Branch 1 stays on TargetSpec v1 ----
        study_a = _open_wave25_study(self)
        ts_v1 = ArtifactService(study_a.conn).put(
            run_id=study_a.run_id,
            content=json.dumps({"version": "v1", "anchor_region": "patch_A", "hotspots": [101, 104]}),
            kind="target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        ts_v2 = ArtifactService(study_a.conn).put(
            run_id=study_a.run_id,
            content=json.dumps({"version": "v2", "anchor_region": "patch_B_distal", "hotspots": [188, 192]}),
            kind="target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(study_a.conn, study_a.run_id, ts_v1, source="target-spec-v1")
        v6_goal.record_observation(study_a.conn, study_a.run_id, ts_v2, source="target-spec-v2")
        study_a.call(study_a.lead, v6_native.DECIDE, {"decision": draft()}, "seal-0")
        lead_a1 = study_a.next_actor("run")

        # Open Branch 1 adopting TargetSpec v1
        dec_b1 = study_a.call(
            lead_a1, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open Branch 1 under TargetSpec v1.",
                    "evidence_refs": [ts_v1],
                    "adopt_governing_versions": [{
                        "branch": "local:branch_v1",
                        "role": "target_spec",
                        "artifact_ref": ts_v1,
                    }],
                    "ops": [{
                        "op": "open_branch",
                        "branch": "local:branch_v1",
                        "hypothesis": "Patch A supports macrocycle anchoring.",
                        "alternative": "Patch A fails steric criteria.",
                        "method_family": "macrocycle_design",
                        "discriminating_observation": "Stage-1 geometry check.",
                        "budget_limits": {"job_submissions": 2, "cpu_seconds": 300},
                        "stop_condition": "Stop after screening.",
                    }],
                }
            },
            "open-branch-v1",
        )
        b1_id = dec_b1["aliases"]["local:branch_v1"]

        # Simulate evidence indicating Patch A failed -> Lead decides to Recycle onto NEW Branch 2 with TargetSpec v2!
        neg_obs = ArtifactService(study_a.conn).put(
            run_id=study_a.run_id,
            content=json.dumps({"branch": b1_id, "passing_candidates": 0, "reason": "steric clash with patch A"}),
            kind="observation",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(study_a.conn, study_a.run_id, neg_obs, source="branch-v1-eval", scope=b1_id)
        lead_a2 = study_a.next_actor("run")
        dec_b2 = study_a.call(
            lead_a2, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Branch 1 yielded 0 passing designs on Patch A; recycle onto new Branch 2 with TargetSpec v2 while keeping Branch 1 under v1.",
                    "evidence_refs": [neg_obs, ts_v2],
                    "adopt_governing_versions": [{
                        "branch": "local:branch_v2",
                        "role": "target_spec",
                        "artifact_ref": ts_v2,
                    }],
                    "ops": [{
                        "op": "open_branch",
                        "branch": "local:branch_v2",
                        "hypothesis": "Distal Patch B avoids steric clash.",
                        "alternative": "Patch B also fails.",
                        "method_family": "macrocycle_design",
                        "discriminating_observation": "Stage-1 geometry check on Patch B.",
                        "budget_limits": {"job_submissions": 2, "cpu_seconds": 300},
                        "stop_condition": "Stop after screening.",
                    }],
                }
            },
            "open-branch-v2-recycle",
        )
        b2_id = dec_b2["aliases"]["local:branch_v2"]
        # Verify strict branch isolation: Branch 1 STILL bound to ts_v1; Branch 2 bound to ts_v2!
        b1_spec = study_a.conn.execute(
            "SELECT artifact_ref FROM p0_branch_adopted_versions WHERE run_id=? AND branch_id=? AND artifact_role='target_spec'",
            (study_a.run_id, b1_id),
        ).fetchone()[0]
        b2_spec = study_a.conn.execute(
            "SELECT artifact_ref FROM p0_branch_adopted_versions WHERE run_id=? AND branch_id=? AND artifact_role='target_spec'",
            (study_a.run_id, b2_id),
        ).fetchone()[0]
        self.assertEqual(b1_spec, ts_v1)
        self.assertEqual(b2_spec, ts_v2)

        # ---- Path B: Reasoned negative conclusion closes cleanly even with >80% budget remaining! ----
        study_b = _open_wave25_study(self)
        # Create a settled FAILED node while >80% of budget remains so recycle_option advisory fires
        neg_dec = study_b.call(
            study_b.lead, v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Run initial test job.",
                    "ops": [{
                        "op": "add_node",
                        "node": "local:neg_job",
                        "capability": "deposited-polymer-record-qc@1",
                        "inputs": [study_b.materials[0]],
                        "parameters": {},
                        "question": "Check baseline coordinates.",
                    }],
                }
            },
            "run-neg-job",
        )
        neg_node_id = neg_dec["aliases"]["local:neg_job"]
        # Mark node FAILED and record node-settled event so Lead wakes with 0 passing jobs + >80% remaining budget
        with store.transaction(study_b.conn):
            study_b.conn.execute("UPDATE v6_nodes SET status='FAILED' WHERE node_id=?", (neg_node_id,))
            store.append_event(
                study_b.conn,
                run_id=study_b.run_id,
                kind="v6.node.settled",
                actor="gx:job",
                subject_kind="node",
                subject_id=neg_node_id,
                payload={"node_id": neg_node_id, "status": "FAILED"},
            )
        lead_b2 = study_b.next_actor("run")
        brief_b2 = study_b.brief(lead_b2)
        # Confirm factual non-blocking adverse/failure offer with >30% budget dimensions in decision_delta
        # (legacy recycle_option retired in Step 8B).
        self.assertNotIn("recycle_option", brief_b2)
        dd_b2 = brief_b2.get("decision_delta") or {}
        offers_b2 = dd_b2.get("generative_offers") or []
        self.assertTrue(offers_b2, dd_b2)
        self.assertEqual(offers_b2[0]["kind"], "reassess_after_adverse_or_failure")
        self.assertTrue(offers_b2[0]["non_blocking"])
        self.assertTrue(offers_b2[0].get("remaining_budget_dimensions"), offers_b2[0])
        # Confirm Lead can close directly with a reasoned scientific negative conclusion (ZERO hard block!)
        closed_neg = study_b.call(
            lead_b2, v6_native.CLOSE,
            {
                "conclusion": (
                    "Negative scientific result: the tested premise is falsified on the supplied structure because "
                    "no feasible steric pocket exists under the PI constraints; additional budget expenditure is unwarranted."
                ),
                "evidence_refs": [study_b.materials[0]],
                "unresolved": ["Alternative scaffolds outside the constrained site were not explored."],
                "stop_reason": "SCIENTIFIC_COMPLETION",
            },
            "close-negative-reasoned",
        )
        self.assertEqual(closed_neg["task_status"], "ACCEPTED")
        self.assertEqual(
            study_b.conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (study_b.run_id,)).fetchone()[0],
            "CLOSING",
        )

    def test_15_cpu_queue_evicts_non_cpu_wait_and_implicit_branch_root_pool_funding(self):
        """Live-v3 regressions: (A) non-CPU wait immediately evicts from job_cpu_waits preventing FIFO
        head-of-line deadlock; (B) implicit measurement branches and open_branch ops without explicit
        budget_limits fund subsequent CPU/GPU jobs on-demand from Run root pool under root_on_demand/1,
        while explicit Lead budget_limits remain strictly enforced."""
        from gx_core.jobs import cpu_queue
        from gx_core.p0 import v6_jobs

        study = _open_wave25_study(self)
        conn = study.conn

        def _wake_lead(tag):
            obs_ref = ArtifactService(conn).put(
                run_id=study.run_id,
                content=json.dumps({"step": tag}),
                kind="observation",
                media_type="application/json",
                put_by="test",
                origin="INGEST",
            ).artifact_ref
            v6_goal.record_observation(conn, study.run_id, obs_ref, source=tag, scope="run")
            return study.next_actor("run")

        # ---- Part B.1: Implicit GX-synthesized measurement branch funds follow-up nodes from root pool ----
        dec1 = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Single-step first node without explicit open_branch.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:imp_1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Check initial PDB record.",
                        }
                    ],
                }
            },
            "imp-branch-dec-1",
        )
        node1_id = dec1["aliases"]["local:imp_1"]
        node1 = v6_jobs._node(conn, study.run_id, node1_id)
        imp_branch_id = node1["branch_id"]
        imp_spec = json.loads(node1["branch_spec"])
        self.assertEqual(imp_spec.get("op"), "open_branch")
        self.assertLessEqual(set(imp_spec.keys()), {"op", "branch", "budget_limits", "state"})
        self.assertEqual(imp_spec["budget_limits"]["job_submissions"], 1)

        # Simulate node1 having already consumed the implicit branch's initial 1 job_submissions allowance
        # by adding a second node omitting branch (auto-attaches to imp_branch_id)
        dec2 = study.call(
            _wake_lead("wake-imp-2"),
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Second node on the same implicit branch should borrow from root pool.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:imp_2",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Follow-up check on implicit branch.",
                        }
                    ],
                }
            },
            "imp-branch-dec-2",
        )
        node2_id = dec2["aliases"]["local:imp_2"]
        node2 = v6_jobs._node(conn, study.run_id, node2_id)
        self.assertEqual(node2["branch_id"], imp_branch_id)
        # Even requesting 2 job_submissions, 1200 cpu_seconds, and 1 gpu_jobs (all above imp_spec's
        # initial {job_submissions:1, cpu_seconds:30}) must pass _branch_room under root_on_demand/1!
        v6_jobs._branch_room(
            conn,
            node2,
            {"job_submissions": 2, "cpu_seconds": 1200, "gpu_jobs": 1, "gpu_minutes": 60},
        )

        # ---- Part B.2: Explicit open_branch omitting budget_limits also funds from root pool ----
        dec_auto = study.call(
            _wake_lead("wake-auto"),
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open an explicit scientific branch without setting a hard budget_limits cap.",
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:auto_funded",
                            "hypothesis": "Follow-up stages need flexible root-pool compute.",
                            "alternative": "Alternative scaffold.",
                            "method_family": "qc_and_design",
                            "discriminating_observation": "QC metrics pass.",
                            "stop_condition": "Stop after QC.",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:auto_funded",
                            "node": "local:auto_node_1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Initial node on omitted-budget branch.",
                        },
                    ],
                }
            },
            "open-branch-omitted-budget",
        )
        auto_node = v6_jobs._node(conn, study.run_id, dec_auto["aliases"]["local:auto_node_1"])
        v6_jobs._branch_room(
            conn,
            auto_node,
            {"job_submissions": 5, "cpu_seconds": 3600, "gpu_jobs": 2, "gpu_minutes": 120},
        )

        # ---- Part B.3: Explicit open_branch WITH Lead budget_limits keeps strict hard caps ----
        dec_capped = study.call(
            _wake_lead("wake-capped"),
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open an explicitly capped CPU-only branch.",
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:explicit_cap",
                            "hypothesis": "CPU-only bounded test.",
                            "alternative": "Stop if insufficient.",
                            "method_family": "qc_only",
                            "discriminating_observation": "Single QC check.",
                            "budget_limits": {"job_submissions": 1, "cpu_seconds": 600, "gpu_jobs": 0},
                            "stop_condition": "Stop after 1 job.",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:explicit_cap",
                            "node": "local:capped_node_1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Bounded QC node.",
                        },
                    ],
                }
            },
            "open-branch-explicit-cap",
        )
        capped_node = v6_jobs._node(conn, study.run_id, dec_capped["aliases"]["local:capped_node_1"])
        with self.assertRaises(BudgetExceeded):
            v6_jobs._branch_room(conn, capped_node, {"job_submissions": 1, "gpu_jobs": 1})
        with self.assertRaises(BudgetExceeded):
            v6_jobs._branch_room(conn, capped_node, {"job_submissions": 2, "cpu_seconds": 30})

        # ---- Part B.4: Minimal explicit open_branch (no extra prose keys) keeps strict hard caps ----
        dec_min_capped = study.call(
            _wake_lead("wake-min-capped"),
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open a minimal explicit branch capped at job_submissions=1.",
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:minimal_explicit_cap",
                            "budget_limits": {"job_submissions": 1},
                        },
                        {
                            "op": "add_node",
                            "branch": "local:minimal_explicit_cap",
                            "node": "local:min_capped_node_1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Single bounded QC node.",
                        },
                    ],
                }
            },
            "open-branch-minimal-explicit-cap",
        )
        min_capped_node = v6_jobs._node(conn, study.run_id, dec_min_capped["aliases"]["local:min_capped_node_1"])
        with self.assertRaises(BudgetExceeded):
            v6_jobs._branch_room(conn, min_capped_node, {"job_submissions": 2})

        # ---- Part A: CPU FIFO queue immediately evicts head node on non-CPU wait ----
        head_key = f"job:{study.run_id}:{node1['operation_key']}"
        behind_key = f"job:{study.run_id}:{node2['operation_key']}"
        # 1) Park node1 at head and node2 behind it via cpu.threads_free
        v6_jobs._record_wait(
            conn,
            node1,
            ResourceDenied(
                "CPU threads busy",
                details={"rule": "cpu.threads_free", "needed": 4, "job_key": head_key},
            ),
        )
        v6_jobs._record_wait(
            conn,
            node2,
            ResourceDenied(
                "CPU threads busy",
                details={"rule": "cpu.threads_free", "needed": 2, "job_key": behind_key},
            ),
        )
        room = {"allowed": 8, "free": 8, "held": 0, "holders": []}
        # While node1 is parked on cpu.threads_free, node2 is legitimately behind node1 in FIFO order
        refusal_before = cpu_queue.refusal(conn, room, 2, behind_key)
        self.assertIsNotNone(refusal_before)
        self.assertEqual(refusal_before.details.get("ahead"), head_key)

        # 2) Node1 now hits a non-CPU wait (BudgetExceeded) -> MUST be evicted from job_cpu_waits immediately!
        budget_err = BudgetExceeded("Branch allowance cannot fund this Job", details={"line": "job_submissions"})
        v6_jobs._record_wait(conn, node1, budget_err)
        self.assertIsNone(
            conn.execute("SELECT 1 FROM job_cpu_waits WHERE job_key=?", (head_key,)).fetchone()
        )
        # Node2 is now at the head of job_cpu_waits and immediately passes cpu_queue.refusal!
        self.assertIsNone(cpu_queue.refusal(conn, room, 2, behind_key))

        # 3) Also verify retroactive eviction even when v6_node_waits ALREADY matches (e.g. after restart)
        with store.transaction(conn):
            cpu_queue.park(conn, study.run_id, node1["node_id"], head_key, 4, "2026-01-01T00:00:00Z", 1)
        self.assertIsNotNone(
            conn.execute("SELECT 1 FROM job_cpu_waits WHERE job_key=?", (head_key,)).fetchone()
        )
        v6_jobs._record_wait(conn, node1, budget_err)
        self.assertIsNone(
            conn.execute("SELECT 1 FROM job_cpu_waits WHERE job_key=?", (head_key,)).fetchone()
        )

        # ---- Part C: resolve + adopt_governing_versions with 0 in-flight work wakes Lead cleanly ----
        study_c = _open_wave25_study(self)
        ts_ref = ArtifactService(study_c.conn).put(
            run_id=study_c.run_id,
            content=json.dumps({"version": "v1", "anchor_region": "patch_A", "hotspots": [101, 104]}),
            kind="target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(study_c.conn, study_c.run_id, ts_ref, source="target-spec-v1")
        study_c.call(study_c.lead, v6_native.DECIDE, {"decision": draft()}, "seal-c0")
        lead_c1 = study_c.next_actor("run")
        study_c.call(
            lead_c1,
            v6_native.DECIDE,
            {
                "decision": {
                    "mode": "resolve",
                    "rationale": "Pin TargetSpec v1 before commissioning GPU design stage.",
                    "evidence_refs": [ts_ref],
                    "adopt_governing_versions": [
                        {"role": "target_spec", "artifact_ref": ts_ref}
                    ],
                    "ops": [],
                }
            },
            "adopt-only-resolve",
        )
        # Zero pending/running nodes and zero open modules -> Lead MUST wake once (not enter operator sleep!)
        wake_tid = v6_goal.ensure_task(study_c.conn, study_c.run_id)
        self.assertIsNotNone(wake_tid)
        # Calling ensure_task again while READY exists stays idempotent (returns None)
        self.assertIsNone(v6_goal.ensure_task(study_c.conn, study_c.run_id))

    def test_16_lazy_env_probe_shorthands_missing_downstream_gpu_zero_cap_and_nonblocking_closeout(self):
        """Wave 2.5+ final directive isolated acceptance:
        1) Fresh --state shows authorized unprobed methods (dependency_ready=None, env_probe_policy=auto_probe_on_use),
           and lazily probes/registers the required env_id from science_environments.json on first use (reusing it thereafter).
        2) Broken/missing unrelated downstream env parks ONLY the dependent node and returns 3-part
           environment_missing_notices in the same turn receipt while ready sibling jobs execute unhindered.
        3) Explicit gpu_jobs=0 hard cap reports accurate BudgetExceeded shortfall and launches 0 GPU jobs.
        4) Named inputs ({role: ref} & [{role, artifact_ref}]), branch_id alias, mode alignment, DB-matching sha256,
           non-comparison disposition, dispatch_example parity, auto_first_use governing version recording
           (never overwriting a frozen version), and gx_request_guidance turn termination all work cleanly.
        5) Closeout factual reminder attaches inside existing brief/receipt without blocking close_run.
        """
        from gx_core.capabilities import environments, science_sites
        from gx_core.p0 import v6_jobs

        # ---- 1) Fresh state: unprobed authorized method visible -> lazy probe via swapped site data ----
        study = _open_wave25_study(self)
        conn = study.conn
        # Remove gx-rfd4-proteina from environments to simulate a brand-new --state dir
        with store.transaction(conn):
            conn.execute("DELETE FROM environments WHERE env_id IN ('gx-rfd4-proteina', 'gx-rfpeptides')")

        # Query catalog & inspect brief summary: unprobed authorized GPU methods MUST be visible with auto_probe_on_use
        q_rfd4 = study.call(
            study.lead, v62_native.QUERY, {"kind": "method", "reference": "rfd4-macrocycle-design@2"}, "q-rfd4-unprobed"
        )
        self.assertIsNone(q_rfd4["capability_facts"]["dependency_ready"])
        self.assertEqual(q_rfd4["capability_facts"]["env_probe_policy"], "auto_probe_on_use")
        self.assertIn("dispatch_example", q_rfd4)
        self.assertEqual(q_rfd4["dispatch_example"]["op"], "add_node")
        example_inputs = q_rfd4["dispatch_example"]["inputs"]
        self.assertIsInstance(example_inputs, list)
        self.assertEqual({entry["role"] for entry in example_inputs}, {"structure", "target_spec"})
        self.assertTrue(all(set(entry) == {"role", "ref"} for entry in example_inputs))

        # Build a temporary fake site config dir (same code path as production; swaps ONLY site data!)
        tmp_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tmp_cfg = tmp_dir / "fake_site_cfg"
        tmp_cfg.mkdir(parents=True, exist_ok=True)
        fake_env_prefix = tmp_dir / "fake_conda" / "gx-rfd4-proteina"
        (fake_env_prefix / "bin").mkdir(parents=True, exist_ok=True)
        # Symlink current python so environments.probe() executes a real interpreter probe cleanly
        py_link = fake_env_prefix / "bin" / "python"
        if not py_link.exists():
            py_link.symlink_to(sys.executable)
        fake_site_doc = {
            "schema": "gx.science_environments/1",
            "environments": [
                {
                    "env_id": "gx-rfd4-proteina",
                    "kind": "CONDA",
                    "prefix": str(fake_env_prefix),
                    "python_executable": "{env.prefix}/bin/python",
                    "families": ["macrocycle_design"],
                },
                {
                    "env_id": "gx-rfpeptides",
                    "kind": "CONDA",
                    "prefix": str(tmp_dir / "nonexistent_rfpep_env"),
                    "python_executable": "{env.prefix}/bin/python",
                    "families": ["macrocycle_design"],
                },
            ],
            "mounts": [],
        }
        (tmp_cfg / "science_environments.json").write_text(json.dumps(fake_site_doc), encoding="utf-8")

        # Create a valid target_spec artifact to test named inputs + auto_first_use governing version recording
        ts_v1 = ArtifactService(conn).put(
            run_id=study.run_id,
            content=json.dumps({"schema": "gx.target_spec/2", "target_id": "6EQE", "target_chains": ["A"], "hotspots": ["A:101"]}),
            kind="target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(conn, study.run_id, ts_v1, source="ts-v1-for-rfd4")
        # Test shorthands: reconsider_when watch alias (job_completed -> job_settled) + DB-matching sha256
        ts_sha = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (ts_v1,)).fetchone()[0]
        study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "mode": "resolve",
                    "rationale": "Wait cleanly using watch alias job_completed.",
                    "ops": [],
                    "reconsider_when": [{"event": "job_completed", "subject_ref": "run"}],
                }
            },
            "shorthand-resolve-watch-alias",
        )
        lead2 = study.next_actor("run")
        # Mismatched sha256 in adopt_governing_versions MUST still be refused!
        with self.assertRaises(SchemaInvalid) as bad_sha:
            study.call(
                lead2,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Test digest mismatch refusal.",
                        "evidence_refs": [ts_v1],
                        "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": ts_v1, "sha256": "0" * 64}],
                        "ops": [],
                    }
                },
                "bad-sha-adopt",
            )
        self.assertEqual(bad_sha.exception.details.get("reason"), "artifact_sha256_mismatch")
        # Matching DB sha256 in adopt_governing_versions is accepted cleanly!
        study.call(
            lead2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Adopt governing spec with redundant DB-matching sha256.",
                    "evidence_refs": [ts_v1],
                    "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": ts_v1, "sha256": ts_sha}],
                    "ops": [],
                }
            },
            "good-sha-adopt",
        )
        lead2 = study.next_actor("run")

        # ---- 2) Dispatch ready node + broken downstream node together using {role: ref} named inputs + branch_id ----
        with patch.object(science_sites, "CONFIG_DIR_OVERRIDE", tmp_cfg), patch.dict(
            os.environ, {"GX_ASH_PROJ_ROOT": str(tmp_dir)}
        ):
            rec = study.call(
                lead2,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Dispatch ready QC + rfd4 (auto-probed healthy) alongside broken downstream rfpeptides.",
                        "evidence_refs": [study.materials[0], ts_v1],
                        "ops": [
                            {
                                "op": "open_branch",
                                "branch": "local:b_combo",
                            },
                            {
                                "op": "add_node",
                                "node": "local:qc_ready",
                                "branch_id": "local:b_combo",
                                "capability": "deposited-polymer-record-qc@1",
                                "inputs": [study.materials[0]],
                                "parameters": {},
                                "question": "Ready CPU QC job.",
                            },
                            {
                                "op": "add_node",
                                "node": "local:rfd4_node",
                                "branch_id": "local:b_combo",
                                "capability": "rfd4-macrocycle-design",
                                "inputs": {"structure": study.materials[0], "target_spec": ts_v1},
                                "parameters": {"num_designs": 2},
                                "question": "RFD4 auto-probed GPU design.",
                            },
                            {
                                "op": "add_node",
                                "node": "local:rfpep_broken",
                                "branch_id": "local:b_combo",
                                "capability": "rfpeptides-macrocycle-design@3",
                                "inputs": [
                                    {"role": "target_spec", "artifact_ref": ts_v1},
                                    {"role": "structure", "artifact_ref": study.materials[0]},
                                ],
                                "parameters": {"num_designs": 2},
                                "question": "Broken downstream env node should park without blocking siblings.",
                            },
                        ],
                    }
                },
                "dispatch-mixed-env",
            )
            self.assertEqual(rec["task_status"], "ACCEPTED")
            # Lazy probe registered gx-rfd4-proteina as HEALTHY and gx-rfpeptides as BROKEN!
            self.assertEqual(environments.readiness_view(conn, "gx-rfd4-proteina")["status"], "HEALTHY")
            self.assertEqual(environments.readiness_view(conn, "gx-rfpeptides")["status"], "BROKEN")
            # Same-turn receipt carries 3-part environment_missing_notices for the broken downstream node!
            notices = rec.get("environment_missing_notices") or []
            rfpep_notice = next((n for n in notices if n["capability"] == "rfpeptides-macrocycle-design@3"), None)
            self.assertIsNotNone(rfpep_notice)
            self.assertEqual(rfpep_notice["missing"]["env_id"], "gx-rfpeptides")
            self.assertIn("ready_envs", rfpep_notice["available_now"])
            self.assertIn("science-env register", rfpep_notice["recovery_entry"])
            # Auto-first-use governing version was recorded cleanly on local:b_combo!
            b_combo_id = rec["aliases"]["local:b_combo"]
            adopted_row = conn.execute(
                "SELECT artifact_ref FROM p0_branch_adopted_versions WHERE run_id=? AND branch_id=? AND artifact_role='target_spec'",
                (study.run_id, b_combo_id),
            ).fetchone()
            self.assertIsNotNone(adopted_row)
            self.assertEqual(adopted_row[0], ts_v1)

            # Reuse check: calling ensure_registered again on gx-rfd4-proteina reuses persisted record (reused=True)
            reused_res = science_sites.ensure_registered(conn, "gx-rfd4-proteina")
            self.assertTrue(reused_res["reused"])
            self.assertTrue(reused_res["ready"])

        # ---- 2b) Verify gx_request_guidance pauses/interrupts current turn immediately while keeping module OPEN ----
        study_guid = _open_wave25_study(self)
        m_g = _open_adhoc_module(study_guid, "turn-pause-check", inputs=study_guid.materials)
        w_g = study_guid.next_actor(m_g["scope"])
        g_res = study_guid.call(
            w_g,
            module_guidance.REQUEST_TOOL,
            {"reason": "Need Lead clarification before compute.", "operation_key": "tp-1"},
            "call-tp-1",
        )
        self.assertTrue(g_res["turn_paused"])
        self.assertIn((w_g.thread, w_g.turn), study_guid.roots._pause_turns)
        self.assertEqual(
            study_guid.conn.execute("SELECT goal_desired FROM p0_roots WHERE thread_id=?", (w_g.thread,)).fetchone()[0],
            "paused",
        )
        self.assertIsNone(
            study_guid.conn.execute("SELECT 1 FROM p0_root_terminals WHERE thread_id=?", (w_g.thread,)).fetchone()
        )
        self.assertEqual(
            study_guid.conn.execute("SELECT status FROM v62_modules WHERE module_instance_id=?", (m_g["module_instance_id"],)).fetchone()[0],
            "OPEN",
        )

        # ---- 3) Explicit gpu_jobs=0 hard cap accurately reports shortfall and launches 0 GPU jobs ----
        study_zero = _open_wave25_study(
            self,
            extra_spec={
                "run_budget": {
                    "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                    "cpu_seconds": 3600, "job_submissions": 10,
                    "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
                },
            },
        )
        ts_z = ArtifactService(study_zero.conn).put(
            run_id=study_zero.run_id,
            content=json.dumps({"schema": "gx.target_spec/2", "target_id": "6EQE", "target_chains": ["A"]}),
            kind="target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(study_zero.conn, study_zero.run_id, ts_z, source="ts-zero")
        study_zero.call(study_zero.lead, v6_native.DECIDE, {"decision": draft()}, "zero-seal")
        z_lead = study_zero.next_actor("run")
        with self.assertRaises(BudgetExceeded) as gpu_zero_err:
            study_zero.call(
                z_lead,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Attempt GPU job under explicit gpu_jobs=0 cap.",
                        "evidence_refs": [study_zero.materials[0], ts_z],
                        "ops": [
                            {
                                "op": "add_node",
                                "capability": "rfd4-macrocycle-design@2",
                                "inputs": {"structure": study_zero.materials[0], "target_spec": ts_z},
                                "parameters": {"num_designs": 2},
                                "question": "Should refuse cleanly under gpu_jobs=0.",
                            }
                        ],
                    }
                },
                "gpu-zero-cap",
            )
        self.assertIn("gpu_jobs", str(gpu_zero_err.exception) + json.dumps(gpu_zero_err.exception.details))
        self.assertEqual(study_zero.conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

        # ---- 4) Non-blocking closeout factual reminder + terminal evidence classification ----
        # Schedule a node that remains PENDING (unexecuted) and verify close_run closes directly in 1 turn
        # with closeout_evidence_record.terminal_evidence_class == 'scheduled_compute_unexecuted'!
        study_close = _open_wave25_study(self)
        study_close.call(
            study_close.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Schedule a compute node that stays unexecuted.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:unrun_node",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study_close.materials[0]],
                            "parameters": {},
                            "question": "Scheduled but unrun.",
                        }
                    ],
                }
            },
            "schedule-unrun",
        )
        v6_goal.record_observation(
            study_close.conn,
            study_close.run_id,
            ArtifactService(study_close.conn).put(
                run_id=study_close.run_id, content='{"ok":true}', kind="observation",
                media_type="application/json", put_by="test", origin="INGEST"
            ).artifact_ref,
            source="wake-close",
        )
        lead_close = study_close.next_actor("run")
        brief_close = study_close.brief(lead_close)
        # Factual unexecuted-compute facts appear directly inside decision_delta.summary (legacy closeout_advisory retired).
        self.assertNotIn("closeout_advisory", brief_close)
        dd_close = brief_close.get("decision_delta") or {}
        self.assertEqual((dd_close.get("summary") or {}).get("unexecuted_node_count"), 1)
        self.assertEqual(len((dd_close.get("summary") or {}).get("unexecuted_nodes") or ()), 1)
        self.assertIn("effort_guidance", brief_close)
        # Close directly with INSUFFICIENT_DATA -> MUST NOT be intercepted for a forced extra round!
        close_rec = study_close.call(
            lead_close,
            v6_native.CLOSE,
            {
                "conclusion": "Closing with scheduled compute still unexecuted.",
                "evidence_refs": [study_close.materials[0]],
                "unresolved": ["Scheduled QC node was not executed."],
                "stop_reason": "INSUFFICIENT_DATA",
            },
            "close-unblocked-1turn",
        )
        self.assertEqual(close_rec["task_status"], "ACCEPTED")
        self.assertEqual(close_rec["closeout_evidence_record"]["terminal_evidence_class"], "scheduled_compute_unexecuted")
        self.assertTrue(close_rec["closeout_evidence_record"]["non_blocking_close"])

    def test_17_ordered_named_slots_governed_convergence_and_all_83_plugins(self):
        """Wave 2.5+ Fusion Step 1 & Step 3:
        1) Per-slot exact assertions bound[role] == requested[role] across Stage-1, Boltz-2,
           Protenix, AF3 co-fold, and AF3 MSA (including trailing & middle optional-role omission
           and legacy alphabetical positional list repair);
        2) Method-level governed-role convergence blocks package-level label bleed onto sibling
           tools (af3-msa-template-search@2, protenix-v2-fold-msa@1);
        3) Three-way slot reconciliation fails fast (platform_slot_binding_mismatch) BEFORE
           submitting any Job if a requested named role ever fails to land in its own slot;
        4) Full installed-plugin release audit verifies ALL 83 installed plugins (53 multi-input
           methods) have 0 argv_template vs plugin.ROLES discrepancies and 0 governed-role bleeds.
        """
        from tests.frozen_method_fixture import frozen_options
        study = _open_wave25_study(self, extra_spec={
            "capability_collections": ["macrocycle_design", "fold_orthogonal"],
            "capability_options": frozen_options("macrocycle-boltz2-cofold-eval@4"),
        })
        conn, rid = study.conn, study.run_id
        assets = ArtifactService(conn)

        struct_ref = study.materials[0]
        ts_ref = assets.put(
            run_id=rid,
            content=json.dumps({
                "schema": "gx.target_spec/2",
                "target_id": "TEST_TARGET",
                "target_chains": ["A"],
                "evaluation_criteria": {"min_ipTM": 0.6},
            }),
            kind="gx_target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        ec_ref = assets.put(
            run_id=rid,
            content=json.dumps({"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.6}),
            kind="gx_evaluation_criteria",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        pc_ref = assets.put(
            run_id=rid,
            content=json.dumps({"schema": "gx.candidate_cohort/1", "candidates": [{"id": "c1", "sequence": "ACDEFGHIK"}]}),
            kind="gx_candidate_cohort",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        msa_ref = assets.put(
            run_id=rid,
            content=json.dumps({
                "dialect": "alphafold3",
                "version": 1,
                "name": "target_msa",
                "modelSeeds": [1],
                "sequences": [{"protein": {"id": "A", "sequence": "MAGSTVLI", "unpairedMsa": ">q\nMAGSTVLI\n"}}],
            }),
            kind="af3_input_json",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        for ref, tag in ((ts_ref, "ts"), (ec_ref, "ec"), (pc_ref, "pc"), (msa_ref, "msa")):
            v6_goal.record_observation(conn, rid, ref, source=tag)

        # Register offline test stubs for GPU co-fold / MSA environments used in this slot-binding test
        for eid in ("boltz2_latest", "af3", "protenix", "protenix_latest", "gx-protenix", "gx-af3", "af3_latest", "gx-boltzgen"):
            environments.register(
                conn,
                {"env_id": eid, "kind": "SYSTEM_BINARY", "python_executable": sys.executable, "requirements": {}},
                actor="wave25-ut",
            )
        # Enable all 6 target capabilities in this Run via official capability_views.change()
        caps_to_select = [
            "macrocycle-stage1-filter@9",
            "macrocycle-boltz2-cofold-eval@8",
            "protenix-20250630-macrocycle-cofold-eval@6",
            "af3-macrocycle-cofold-eval@3",
            "af3-msa-template-search@3",
            "protenix-v2-fold-msa@1",
        ]
        for cap in caps_to_select:
            cur_view = capability_views.current(conn, rid)
            if cap not in cur_view["active"]:
                capability_views.change(
                    conn,
                    rid,
                    enable=cap,
                    expected_revision=cur_view["revision"],
                    request_id=f"sel-t17-{cap}",
                )
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "seal-init-17")
        lead = study.next_actor("run")
        # Adopt governing versions on a test branch
        ts_sha = assets.describe(ts_ref)["sha256"]
        ec_sha = assets.describe(ec_ref)["sha256"]
        with store.transaction(conn, transaction_owner="Test17", operation="adopt_gov", run_id=rid) as tx:
            seat_routing.record_explicit_governing_adoptions(
                tx,
                rid,
                decision_ref="dec_test_17",
                event_id=1,
                actor="test",
                adoptions=[
                    {"branch_id": "branch_t17", "artifact_role": "target_spec", "artifact_ref": ts_ref, "artifact_sha256": ts_sha},
                    {"branch_id": "branch_t17", "artifact_role": "evaluation_criteria", "artifact_ref": ec_ref, "artifact_sha256": ec_sha},
                ],
            )

        def _bind_named(cap: str, raw_inputs, params=None):
            op = {"op": "add_node", "capability": cap, "inputs": raw_inputs}
            norm = v624_operations._normalize_named_inputs(conn, rid, op, 0, working_plan_policy=True)
            if norm is None:
                norm_list, req_named = list(raw_inputs), None
            else:
                norm_list, _ports, req_named = norm
            view = registry.candidate(conn, cap)
            bound, _ = v6_jobs.bind_inputs(conn, rid, cap, view, norm_list, params or {}, writable=False)
            ledger, mismatches = fault_triage.reconcile_and_record(
                conn,
                run_id=rid,
                node_id=f"node_sim_{cap}",
                branch_id="branch_t17",
                capability=cap,
                bound_slots=bound,
                resolved_requested=req_named,
                persist=False,
            )
            return bound, ledger, mismatches

        # 1a) macrocycle-stage1-filter@9: 3-input named, 2-input trailing omitted, AND arbitrary-order named list
        # (silent alphabetical positional guessing via biology artifact-kind heuristics was deleted in Batch 2)
        for raw_in, expected in (
            ({"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref}, {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref}),
            ({"structure": struct_ref, "target_spec": ts_ref}, {"structure": struct_ref, "target_spec": ts_ref}),
            (
                [{"role": "parent_cohort", "ref": pc_ref}, {"role": "structure", "ref": struct_ref}, {"role": "target_spec", "ref": ts_ref}],
                {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
            ),
        ):
            bound, ledger, mm = _bind_named("macrocycle-stage1-filter@9", raw_in)
            self.assertEqual(mm, [])
            self.assertEqual(ledger["reconciliation_status"], "MATCHED")
            for role, ref in expected.items():
                self.assertEqual(bound[role], ref)

        # 1b) macrocycle-boltz2-cofold-eval@8: 4-input, 2-input, trailing omitted, AND MIDDLE-OMITTED evaluation_criteria!
        for raw_in, expected in (
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "parent_cohort": pc_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "parent_cohort": pc_ref},
            ),
            ({"structure": struct_ref, "target_spec": ts_ref}, {"structure": struct_ref, "target_spec": ts_ref}),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
            ),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
            ),
        ):
            bound, ledger, mm = _bind_named("macrocycle-boltz2-cofold-eval@8", raw_in)
            self.assertEqual(mm, [])
            self.assertEqual(ledger["reconciliation_status"], "MATCHED")
            for role, ref in expected.items():
                self.assertEqual(bound[role], ref)

        # 1c) protenix-20250630-macrocycle-cofold-eval@6: 4-input, trailing target_msa omitted, AND middle evaluation_criteria omitted!
        for raw_in, expected in (
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "target_msa": msa_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "target_msa": msa_ref},
            ),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
            ),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "target_msa": msa_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "target_msa": msa_ref},
            ),
        ):
            bound, ledger, mm = _bind_named("protenix-20250630-macrocycle-cofold-eval@6", raw_in)
            self.assertEqual(mm, [])
            self.assertEqual(ledger["reconciliation_status"], "MATCHED")
            for role, ref in expected.items():
                self.assertEqual(bound[role], ref)

        # 1d) af3-macrocycle-cofold-eval@3: 4-input, trailing target_msa_data omitted, AND middle evaluation_criteria omitted!
        for raw_in, expected in (
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "target_msa_data": msa_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref, "target_msa_data": msa_ref},
            ),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "evaluation_criteria": ec_ref},
            ),
            (
                {"structure": struct_ref, "target_spec": ts_ref, "target_msa_data": msa_ref},
                {"structure": struct_ref, "target_spec": ts_ref, "target_msa_data": msa_ref},
            ),
        ):
            bound, ledger, mm = _bind_named("af3-macrocycle-cofold-eval@3", raw_in)
            self.assertEqual(mm, [])
            self.assertEqual(ledger["reconciliation_status"], "MATCHED")
            for role, ref in expected.items():
                self.assertEqual(bound[role], ref)

        # 1e) af3-msa-template-search@3 (1-input & 2-input) + governed-role convergence (NO evaluation_criteria bleed!)
        for raw_in, expected in (
            ({"input": msa_ref}, {"input": msa_ref}),
            ({"input": msa_ref, "target_spec": ts_ref}, {"input": msa_ref, "target_spec": ts_ref}),
        ):
            bound, ledger, mm = _bind_named("af3-msa-template-search@3", raw_in)
            self.assertEqual(mm, [])
            self.assertEqual(ledger["reconciliation_status"], "MATCHED")
            for role, ref in expected.items():
                self.assertEqual(bound[role], ref)
        self.assertIsNone(p0_manifest._resolve_required_governed_roles(conn, rid, "af3-msa-template-search@3"))
        self.assertIsNone(p0_manifest._resolve_required_governed_roles(conn, rid, "protenix-v2-fold-msa@1"))
        # While co-fold evaluators STILL require target_spec + evaluation_criteria!
        self.assertEqual(
            set(p0_manifest._resolve_required_governed_roles(conn, rid, "af3-macrocycle-cofold-eval@3") or ()),
            {"target_spec", "evaluation_criteria"},
        )

        # 2) Three-way slot reconciliation fail-fast BEFORE job submission when a buggy bind() swaps slots!
        dec_rec = study.call(
            lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Dispatch named Stage-1 node to test three-way slot ledger fail-fast.",
                    "evidence_refs": [struct_ref, ts_ref, pc_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:s1_check",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
                            "parameters": {},
                            "question": "Check Stage-1 three-way slot enforcement.",
                        }
                    ],
                }
            },
            "dec-slot-failfast",
        )
        s1_node_id = dec_rec["aliases"]["local:s1_check"]
        # Verify requested named slots were persisted at commit time!
        self.assertEqual(
            fault_triage.requested_slots_for_node(conn, s1_node_id),
            {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
        )
        s1_node = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (s1_node_id,)).fetchone()
        jobs_before = conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
        # Force a simulated buggy bind_inputs returning swapped structure/target_spec
        def _buggy_bind(*_a, **_kw):
            return {"structure": pc_ref, "target_spec": struct_ref, "parent_cohort": ts_ref}, {}
        with patch.object(v6_jobs, "bind_inputs", side_effect=_buggy_bind):
            with self.assertRaises(SchemaInvalid) as slot_err:
                v6_jobs._compile(conn, s1_node, [struct_ref, ts_ref, pc_ref])
        self.assertEqual(slot_err.exception.details.get("reason"), "platform_slot_binding_mismatch")
        self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], jobs_before)
        persisted_ledger = fault_triage.ledger_for_node(conn, s1_node_id)
        self.assertEqual(persisted_ledger["reconciliation_status"], "MISMATCH")
        self.assertGreaterEqual(len(persisted_ledger["mismatches"]), 1)

        # 3) Full 83-plugin release audit: ALL installed plugins & multi-input methods
        wp = json.loads((config.CONFIG_DIR / "workflow_packages.json").read_text(encoding="utf-8"))["plugins"]
        loaded = plugin_loader.bootstrap(selected=[tuple(r["path"].split("/")) for r in wp])
        self.assertGreaterEqual(len(loaded.plugins), 83)
        multi_checked = 0
        for pkg in loaded.plugins.values():
            methods = goal_plugins._methods(pkg)
            pkg_gov = str(pkg.manifest.labels.get("gx_required_governed_roles") or "").strip()
            for cap_ver, ref in sorted(methods.items()):
                try:
                    bundle = shipped._package_bundle(pkg, ref)
                except Exception:
                    continue
                mdoc = bundle["manifest"]
                ordered = cap_manifest.ordered_input_roles(mdoc)
                alpha_set = set(cap_manifest.input_roles(mdoc))
                hooks = pkg.contributions.goal_methods.get(cap_ver)
                if len(ordered) >= 2:
                    multi_checked += 1
                    if hooks and hooks.bind:
                        mod = sys.modules.get(hooks.bind.__module__)
                        plugin_roles = getattr(mod, "ROLES", None) if mod else None
                        if isinstance(plugin_roles, (tuple, list)) and set(plugin_roles) == alpha_set:
                            self.assertEqual(list(plugin_roles), ordered, f"Role order mismatch on {cap_ver}")
                desc = {
                    "capability_version": cap_ver,
                    "plugin": goal_plugins._document(pkg.pin),
                    "provider_closure": [goal_plugins._document(pkg.pin)],
                }
                if hooks and hooks.describe:
                    desc.update(hooks.describe(cap_ver))
                resolved_gov = p0_manifest._resolve_required_governed_roles(
                    conn, rid, cap_ver, local={"descriptor": desc}, bundle=bundle
                )
                if resolved_gov:
                    effective_declared = set(alpha_set) | ({"candidate_cohort"} if "parent_cohort" in alpha_set else set())
                    self.assertTrue(
                        set(resolved_gov) <= effective_declared,
                        f"Undeclared governed role bleed on {cap_ver}: {resolved_gov} vs {effective_declared}",
                    )
                if len(methods) > 1 and pkg_gov and not (hooks and hooks.describe):
                    other_has_describe = any(
                        oc != cap_ver and oh.describe is not None for oc, oh in pkg.contributions.goal_methods.items()
                    )
                    if other_has_describe:
                        self.assertIsNone(resolved_gov, f"Package label bled onto sibling {cap_ver}")
        self.assertGreaterEqual(multi_checked, 53)

    def test_18_incident_coalescing_on_demand_fault_triage_and_zero_overhead_normal_run(self):
        """Section 5 zero-overhead deterministic isolation & minimal read-only diagnostic sub-seat:
        1) Normal run (0 failures) and scientific zero-pass SUCCEEDED node -> NO fault_incidents,
           0 diagnostic wakes, 0 extra turns;
        2) Pre-fix mis-slotted 14x Stage-1 failures coalesce into 1 platform_binding_mismatch
           (BLOCKED_PLATFORM) incident with 0 diagnostic wakes;
        3) First-occurrence routine downstream failure + damaged shared input blast-radius isolation:
           - Coalesces into 1 incident with 0 diagnostic wakes on first occurrence!
           - Pauses ONLY pending descendants depending on the failed node or damaged shared input,
             leaving unaffected sibling pending nodes untouched!
        4) Same-cause recurrence AFTER a substantive fix (changed input/param signature) with unknown
           root cause wakes ONE strictly READ-ONLY diagnostic sub-seat:
           - capabilities == [], NO gx_decide_revision / gx_python_transform / gx_select_capability;
           - Budget auto-reserved from root: api_calls <= 3, explicit job_submissions == 0, gpu_jobs == 0;
           - Attempting gx_decide_revision is explicitly refused (module_readonly_no_dispatch);
           - Submitting minimal 3-field diagnostic payload {operation_key, root_cause, failing_handoff,
             recovery_artifact?} auto-assembles outer sourced report from authentic read receipts!
           - Repeating the same cause with unchanged evidence NEVER re-wakes a second diagnostic sub-seat!
        5) Unexplained original-artifact contradiction also wakes ONE read-only diagnostic sub-seat
           even when root budget has explicit gpu_jobs=0!
        """
        study = _open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        assets = ArtifactService(conn)

        # 1) Normal run zero overhead: brief has NO fault_incidents key
        lead0_brief = study.brief(study.lead)
        self.assertNotIn("fault_incidents", lead0_brief)
        self.assertEqual(fault_triage.brief_incidents(conn, rid), [])

        struct_ref = study.materials[0]
        alt_struct_ref = assets.put(
            run_id=rid,
            content="data_ALT\n_atom_site.id 1\n",
            kind="mmcif_structure",
            media_type="chemical/x-mmcif",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        ts_ref = assets.put(
            run_id=rid,
            content=json.dumps({"schema": "gx.target_spec/2", "target_id": "T18", "target_chains": ["A"]}),
            kind="gx_target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        pc_ref = assets.put(
            run_id=rid,
            content=json.dumps({"schema": "gx.candidate_cohort/1", "candidates": []}),
            kind="gx_candidate_cohort",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(conn, rid, alt_struct_ref, source="alt18")
        v6_goal.record_observation(conn, rid, ts_ref, source="ts18")
        v6_goal.record_observation(conn, rid, pc_ref, source="pc18")

        # 2) Pre-fix mis-slotted 14x Stage-1 failures coalesce into 1 incident + stop-loss (0 diagnostic wakes)
        for i in range(14):
            nid = f"node_prefix_s1_{i:02d}"
            ledger, _ = fault_triage.reconcile_and_record(
                conn,
                run_id=rid,
                node_id=nid,
                branch_id="branch_main",
                capability="macrocycle-stage1-filter@4",
                bound_slots={"structure": pc_ref, "target_spec": struct_ref, "parent_cohort": ts_ref},
                resolved_requested={"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
                persist=True,
            )
            with store.transaction(conn, transaction_owner="Test18", operation="prefix_fail", run_id=rid) as tx:
                inc = fault_triage.record_node_failure(
                    tx,
                    rid,
                    {"node_id": nid, "branch_id": "branch_main", "job_id": None},
                    capability="macrocycle-stage1-filter@4",
                    reason=f"Job input {struct_ref} for role target_spec does not match branch branch_main's governing adopted version {ts_ref}",
                    event_id=100 + i,
                    slot_ledger=ledger,
                )
            self.assertEqual(inc["classification"], "platform_binding_mismatch")
            self.assertEqual(inc["status"], "BLOCKED_PLATFORM")
            self.assertFalse(inc["diagnostic_eligible"])
            if i == 0:
                self.assertIn("target_spec", inc["diagnosis"])
                self.assertIn("NOT", inc["diagnosis"])
            self.assertIsNone(fault_triage.maybe_open_triage_module(conn, rid, inc["incident_id"]))

        incs = fault_triage.brief_incidents(conn, rid)
        self.assertEqual(len(incs), 1)
        self.assertEqual(incs[0]["occurrence_count"], 14)

        # 3) First-occurrence routine downstream failure: 0 diagnostic wakes + blast-radius isolation!
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "seal-18")
        lead1 = study.next_actor("run")
        self.assertEqual(len(study.brief(lead1).get("fault_incidents", [])), 1)

        dec_s1 = study.call(
            lead1,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Dispatch Stage-1 node, a dependent child, a shared-input consumer, and an unrelated sibling.",
                    "evidence_refs": [struct_ref, alt_struct_ref, ts_ref, pc_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:s1_fail",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
                            "parameters": {},
                            "question": "Stage-1 screening (initial attempt).",
                        },
                        {
                            "op": "add_node",
                            "node": "local:s1_descendant",
                            "capability": "macrocycle-stage1-filter@9",
                            "depends_on": ["local:s1_fail"],
                            "inputs": {"structure": alt_struct_ref, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Dependent descendant paused by blast-radius isolation.",
                        },
                        {
                            "op": "add_node",
                            "node": "local:s1_shared_consumer",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_ref, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Pending sibling sharing damaged struct_ref.",
                        },
                        {
                            "op": "add_node",
                            "node": "local:s1_healthy_sibling",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": alt_struct_ref, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Unaffected sibling using alt_struct_ref MUST remain PENDING.",
                        },
                    ],
                }
            },
            "dec-s1-first-fail",
        )
        s1_nid = dec_s1["aliases"]["local:s1_fail"]
        desc_nid = dec_s1["aliases"]["local:s1_descendant"]
        shared_nid = dec_s1["aliases"]["local:s1_shared_consumer"]
        healthy_nid = dec_s1["aliases"]["local:s1_healthy_sibling"]
        s1_row = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (s1_nid,)).fetchone()
        with store.transaction(conn, transaction_owner="Test18", operation="adopt_branch_ts", run_id=rid) as tx:
            seat_routing.record_explicit_governing_adoptions(
                tx,
                rid,
                decision_ref=dec_s1["decision_ref"],
                event_id=200,
                actor="test",
                adoptions=[{
                    "branch_id": s1_row["branch_id"],
                    "artifact_role": "target_spec",
                    "artifact_ref": ts_ref,
                    "artifact_sha256": assets.describe(ts_ref)["sha256"],
                }],
            )
        # First deterministic failure naming damaged shared input struct_ref
        v6_jobs._finish(
            conn,
            s1_row,
            "FAILED",
            job_id=None,
            job_status="FAILED",
            reason="RUNTIME_ERROR: input structure contains unmapped residue token UNK",
            failure_detail={"damaged_artifact_ref": struct_ref},
        )
        # Blast-radius isolation: dependent descendant & damaged shared-input consumer BLOCKED, unaffected sibling STILL PENDING!
        self.assertEqual(conn.execute("SELECT status FROM v6_nodes WHERE node_id=?", (desc_nid,)).fetchone()[0], "BLOCKED")
        self.assertEqual(conn.execute("SELECT status FROM v6_nodes WHERE node_id=?", (shared_nid,)).fetchone()[0], "BLOCKED")
        self.assertEqual(conn.execute("SELECT status FROM v6_nodes WHERE node_id=?", (healthy_nid,)).fetchone()[0], "PENDING")
        # ZERO diagnostic sub-seat opened on first-occurrence deterministic failure!
        diag_mods_after_first = conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchall()
        self.assertEqual(len(diag_mods_after_first), 0)

        # 4) Lead applies a substantive fix (new input alt_struct_ref) and dispatches again; same cause recurs!
        lead2 = study.next_actor("run")
        dec_s1_fix = study.call(
            lead2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Substantive fix attempt using cleaned alt_struct_ref.",
                    "evidence_refs": [alt_struct_ref, ts_ref, pc_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:s1_after_fix",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": alt_struct_ref, "target_spec": ts_ref, "parent_cohort": pc_ref},
                            "parameters": {},
                            "question": "Stage-1 screening after substantive input fix.",
                        }
                    ],
                }
            },
            "dec-s1-after-fix",
        )
        s1_fix_nid = dec_s1_fix["aliases"]["local:s1_after_fix"]
        s1_fix_row = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (s1_fix_nid,)).fetchone()
        v6_jobs._finish(
            conn,
            s1_fix_row,
            "FAILED",
            job_id=None,
            job_status="FAILED",
            reason="RUNTIME_ERROR: input structure contains unmapped residue token UNK",
        )

        # Phase 16 default: ZERO auto-spawned diagnostic sub-seats on job failure (Lead gets raw incident directly)!
        diag_mods_default = conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchall()
        self.assertEqual(len(diag_mods_default), 0)
        # Explicit Lead diagnostic help request opens ONE strictly read-only diagnostic sub-seat!
        recur_inc = conn.execute(
            "SELECT incident_id FROM p0_fault_incidents WHERE run_id=? AND latest_node_id=? ORDER BY updated_at DESC LIMIT 1",
            (rid, s1_fix_nid),
        ).fetchone()
        self.assertIsNotNone(recur_inc)
        opened_diag = fault_triage.open_diagnostic_for_help_request(
            conn, rid, reason="Lead requested diagnostic inspection for recurring Stage-1 failure", incident_id=recur_inc["incident_id"],
        )
        self.assertIsNotNone(opened_diag)
        diag_mods = conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchall()
        self.assertEqual(len(diag_mods), 1)
        dmod = diag_mods[0]
        dgrant = json.loads(dmod["grant_json"])
        dbudget = json.loads(dmod["budget_json"])
        # Read-only invariants: capabilities == [], NO job-dispatch tools, api_calls <= 3, explicit 0 job/GPU quota!
        self.assertEqual(dgrant["capabilities"], [])
        self.assertTrue(dgrant["diagnostic_readonly"])
        for forbidden in ("gx_decide_revision", "gx_python_transform", "gx_select_capability", "gx_open_module"):
            self.assertNotIn(forbidden, dgrant["tools"])
        self.assertLessEqual(dbudget["api_calls"], 3)
        self.assertGreaterEqual(dbudget["api_calls"], 1)
        self.assertEqual(dbudget.get("job_submissions", 0), 0)
        self.assertEqual(dbudget.get("gpu_jobs", 0), 0)
        self.assertEqual(dbudget.get("gpu_minutes", 0), 0)
        self.assertIn(alt_struct_ref, dgrant["input_refs"])
        self.assertIn(ts_ref, dgrant["input_refs"])
        v62_modules.require_active(conn, rid, dmod["scope"])

        # Inspect brief and verify gx_decide_revision is absent from tools AND refused if attempted!
        dw = study.next_actor(dmod["scope"])
        dbrief = study.brief(dw)
        self.assertIn("fault_triage_context", dbrief)
        self.assertTrue(dbrief["fault_triage_context"]["readonly_diagnostic"])
        self.assertEqual(dbrief["fault_triage_context"]["classification"], "post_fix_recurrence_unknown")
        self.assertNotIn("gx_decide_revision", dbrief["allowed_tools"])
        with self.assertRaises(ScopeDenied) as ro_err:
            v6_decisions.prepare(
                conn,
                run_id=rid,
                task_id=dw.task_id,
                lease_id=dw.lease_id,
                thread_id=dw.thread,
                turn_id=dw.turn,
                call_id="diag-forbid-decide",
                decision=draft(),
            )
        self.assertEqual(ro_err.exception.details.get("reason"), "module_readonly_no_dispatch")

        # Diagnostic sub-seat reads real artifact and submits MINIMAL 3-field report -> GX auto-assembles outer report!
        study.call(dw, "gx_read_artifact", {"ref": ts_ref}, "diag-read-ts")
        drep = study.call(
            dw,
            v62_native.REPORT,
            {
                "operation_key": "diag-min-1",
                "root_cause": "unknown",
                "failing_handoff": "macrocycle-stage1-filter@4:structure_residue_parser",
                "recovery_artifact": ts_ref,
            },
            "diag-submit-min",
        )
        self.assertEqual(drep["status"], "COMPLETE")
        self.assertEqual(drep["source_refs"], [ts_ref])
        bundle_doc = assets.read_json(drep["report_ref"])
        self.assertTrue(bundle_doc["diagnostic_summary"]["auto_assembled_from_receipts"])
        self.assertTrue(bundle_doc["diagnostic_summary"]["root_cause_unknown"])
        self.assertEqual(
            bundle_doc["diagnostic_summary"]["failing_handoff"],
            "macrocycle-stage1-filter@4:structure_residue_parser",
        )
        self.assertEqual(bundle_doc["diagnostic_summary"]["recovery_artifact"], ts_ref)
        self.assertEqual(len(bundle_doc["findings"]), 1)
        self.assertEqual(bundle_doc["findings"][0]["source_refs"], [ts_ref])

        # Verify ZERO jobs were submitted by the diagnostic sub-seat!
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=? AND branch_id=?", (rid, dmod["branch_id"])).fetchone()[0],
            0,
        )

        # Repeating the exact same cause with UNCHANGED evidence must NOT re-wake a second diagnostic sub-seat!
        inc_id = dgrant["fault_triage_incident_id"]
        with store.transaction(conn, transaction_owner="Test18", operation="repeat_same_ev", run_id=rid) as tx:
            rep_inc = fault_triage.record_node_failure(
                tx,
                rid,
                dict(s1_fix_row),
                capability="macrocycle-stage1-filter@4",
                reason="RUNTIME_ERROR: input structure contains unmapped residue token UNK",
                event_id=299,
            )
        self.assertFalse(rep_inc["diagnostic_eligible"])
        self.assertIsNone(fault_triage.maybe_open_triage_module(conn, rid, inc_id))
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
                (rid,),
            ).fetchone()[0],
            1,
        )

        # 5) Unexplained original contradiction wakes ONE read-only diagnostic sub-seat even on explicit gpu_jobs=0 Run!
        study_nogpu = _open_wave25_study(
            self,
            extra_spec={
                "run_budget": {
                    "api_calls": 40, "tokens": 100000, "worker_tasks": 40,
                    "cpu_seconds": 60000, "job_submissions": 20,
                    "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
                },
            },
        )
        c2, r2 = study_nogpu.conn, study_nogpu.run_id
        assets2 = ArtifactService(c2)
        m0 = assets2.put(
            run_id=r2,
            content=json.dumps({
                "dialect": "alphafold3",
                "version": 1,
                "name": "contra_target",
                "modelSeeds": [1],
                "sequences": [{"protein": {"id": "A", "sequence": "MAGSTVLI"}}],
            }),
            kind="af3_input_json",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(c2, r2, m0, source="m0_json")
        study_nogpu.call(study_nogpu.lead, v6_native.DECIDE, {"decision": draft()}, "seal-nogpu")
        lead_ng = study_nogpu.next_actor("run")
        dec_c = study_nogpu.call(
            lead_ng,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Dispatch CPU node for contradiction wake test on gpu_jobs=0 Run.",
                    "evidence_refs": [m0],
                    "ops": [{
                        "op": "add_node",
                        "node": "local:contra_node",
                        "capability": "af3-msa-template-search@1",
                        "inputs": [m0],
                        "question": "Check contradiction wake.",
                    }],
                }
            },
            "dec-contra-nogpu",
        )
        cn_id = dec_c["aliases"]["local:contra_node"]
        cn_row = c2.execute("SELECT * FROM v6_nodes WHERE node_id=?", (cn_id,)).fetchone()
        v6_jobs._finish(
            c2,
            cn_row,
            "FAILED",
            job_id=None,
            job_status="FAILED",
            reason="UNEXPLAINED_CONTRADICTION: contradiction between original structure coordinates and frozen stereochemistry record",
            failure_detail={"unexplained_contradiction": True, "contradiction_refs": [m0]},
        )
        # Default auto-spawn is OFF (0 auto-opened modules); explicit help opens ONE even on gpu_jobs=0 Run!
        c_diag_auto = c2.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (r2,),
        ).fetchall()
        self.assertEqual(len(c_diag_auto), 0)
        c_inc = c2.execute(
            "SELECT incident_id FROM p0_fault_incidents WHERE run_id=? AND latest_node_id=? LIMIT 1",
            (r2, cn_id),
        ).fetchone()
        self.assertIsNotNone(c_inc)
        self.assertIsNotNone(
            fault_triage.open_diagnostic_for_help_request(
                c2, r2, reason="Lead requested contradiction audit", incident_id=c_inc["incident_id"],
            )
        )
        c_diag = c2.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (r2,),
        ).fetchall()
        self.assertEqual(len(c_diag), 1)
        c_budget = json.loads(c_diag[0]["budget_json"])
        self.assertEqual(c_budget["gpu_jobs"], 0)
        self.assertEqual(c_budget["gpu_minutes"], 0)
        self.assertEqual(c_budget["job_submissions"], 0)
        self.assertLessEqual(c_budget["api_calls"], 3)
        self.assertTrue(fault_triage.is_triage_branch(c2, r2, c_diag[0]["branch_id"]))

    def test_19_reply_module_preverifies_completed_jobs_outside_transaction(self):
        """Regression: gx_reply_module on an OPEN module with SUCCEEDED jobs must verify job proofs
        OUTSIDE the write transaction (avoiding RuntimeError from confirmed_result_identity)."""
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]
        opened = _open_adhoc_module(
            study,
            "guidance-with-succeeded-jobs",
            inputs=[cif_ref],
            sub_budget={"api_calls": 10, "worker_tasks": 4},
        )
        mid = opened["module_instance_id"]
        scope = opened["scope"]
        mod_row = study.conn.execute(
            "SELECT * FROM v62_modules WHERE module_instance_id=?", (mid,)
        ).fetchone()

        w0 = study.next_actor(scope)
        g1 = study.call(
            w0,
            module_guidance.REQUEST_TOOL,
            {
                "reason": "Need Lead guidance after completing 1 literature query job.",
                "options": ["Proceed with fallback", "Abort"],
                "artifact_refs": [cif_ref],
                "operation_key": "guid-after-job-r1",
            },
            "call-guid-after-job-r1",
        )
        self.assertEqual(g1["status"], "needs_guidance")

        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "lead-pass-guid-job")

        # Simulate a SUCCEEDED node on this module's branch prior to freezing lead1's brief and gx_reply_module.
        gv_row = study.conn.execute(
            "SELECT version FROM v6_graph_versions WHERE run_id=? ORDER BY version DESC LIMIT 1",
            (study.run_id,),
        ).fetchone()
        with study.conn:
            if gv_row is None:
                gv = 1
                study.conn.execute(
                    """INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref)
                       VALUES(?,?,?,?,?,?)""",
                    (study.run_id, gv, "0" * 64, None, "{}", cif_ref),
                )
            else:
                gv = gv_row[0]
            study.conn.execute(
                """INSERT OR IGNORE INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status)
                   VALUES(?,?,?,?,?)""",
                (
                    mod_row["branch_id"],
                    study.run_id,
                    cif_ref,
                    json.dumps({"module_instance_id": mid, "branch": mod_row["branch_id"], "op": "open_branch"}),
                    "OPEN",
                ),
            )
            study.conn.execute(
                """INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,
                                        operation_key,status,job_id,result_ref,exec_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "node_guidance_done_1",
                    study.run_id,
                    mod_row["branch_id"],
                    gv,
                    cif_ref,
                    json.dumps({"branch": mod_row["branch_id"], "capability": "literature-query@2", "inputs": []}),
                    "op_guidance_done_1",
                    "SUCCEEDED",
                    None,
                    cif_ref,
                    "exec_stub_1",
                ),
            )

        lead1 = study.next_actor("run")

        seen_tx_states = []
        fake_proof = [{"node_id": "node_guidance_done_1", "job_id": "gxj_stub_1", "artifact_ref": cif_ref}]

        def _check_outside_tx(conn, module, nodes):
            seen_tx_states.append(bool(conn.in_transaction))
            if conn.in_transaction:
                raise RuntimeError("Verify original input files outside the graph writer")
            return list(fake_proof)

        with patch.object(v62_modules, "_verified_jobs", side_effect=_check_outside_tx):
            r1 = study.call(
                lead1,
                module_guidance.REPLY_TOOL,
                {
                    "module_instance_id": mid,
                    "message": "Proceed with the fallback using the completed literature results.",
                    "operation_key": "reply-after-job-r1",
                },
                "call-reply-after-job-r1",
            )
        self.assertEqual(r1["status"], "REPLIED")
        self.assertEqual(seen_tx_states, [False])

        # Continuation task brief must carry the pre-verified job proof.
        cont_ctx_ref = study.conn.execute(
            "SELECT context_ref FROM v6_decision_tasks WHERE task_id=?",
            (r1["continuation_task_id"],),
        ).fetchone()[0]
        snap = json.loads(
            study.conn.execute(
                "SELECT snapshot_json FROM research_contexts WHERE context_ref=?",
                (cont_ctx_ref,),
            ).fetchone()[0]
        )
        self.assertEqual(snap["verified_jobs"], fake_proof)

        # Direct in-transaction call without pre-verified proofs must fail fast instead of calling disk verify.
        grow = study.conn.execute(
            "SELECT * FROM p0_module_guidance WHERE guidance_id=?", (g1["guidance_id"],)
        ).fetchone()
        with self.assertRaises(RuntimeError):
            v62_modules.create_guidance_continuation_task(study.conn, mod_row, grow)

    def test_20_effort_guidance_scale_seeds_candidates_convergence_and_compact_delivery(self):
        """Effort tiers (quick/medium/deep) encode exploration scale, multi-seed stability,
        candidate batch/screening/re-evaluation breadth, targeted controls/ablations, and
        autonomous convergence without rigid counts, and survive brief pagination."""
        from gx_core.p0 import v62_lead

        # 1) Developer instructions direct Lead to effort_guidance and domain-neutral candidate pool retention before screening
        self.assertIn("effort_guidance", v6_native.RESEARCH_INSTRUCTIONS)
        self.assertIn("effort_guidance", v6_native.RUN_CLOSE_INSTRUCTIONS)
        self.assertIn("do not keep only a single top-1 candidate output", v6_native.RESEARCH_INSTRUCTIONS)
        self.assertIn("retain the full candidate pool", v6_native.RUN_CLOSE_INSTRUCTIONS)

        # 2) Live working-plan briefs populate tier-specific effort_guidance for quick, medium, deep
        briefs = {}
        for effort in ("quick", "medium", "deep"):
            study = _open_wave25_study(self, extra_spec={"research_effort": effort})
            brief = study.brief(study.lead)
            self.assertEqual(brief.get("research_effort"), effort)
            guidance = brief.get("effort_guidance", "")
            self.assertEqual(guidance, v6_goal.effort_guidance_for(effort))
            # Shared autonomous scaling & convergence rules across all tiers
            self.assertIn(f"PI effort={effort}:", guidance)
            self.assertIn("autonomously adjusts exploration volume", guidance)
            self.assertIn("Deterministic steps do not need repetition", guidance)
            self.assertIn("converge once conclusions stabilize", guidance)
            self.assertIn("no fixed tool count, channel count, or required order", guidance)
            briefs[effort] = (study, brief)

        # quick: focused primary route, lean sampling, domain-agnostic (zero hardcoded biology prose)
        quick_text = briefs["quick"][1]["effort_guidance"]
        self.assertIn("focused primary route", quick_text)
        self.assertIn("evaluate before filtering", quick_text)
        for domain_term in ("protein", "macrocycle", "enzyme", "receptor MSA"):
            self.assertNotIn(domain_term, quick_text.lower())
        quick_targets = v6_goal.effort_targets_for("quick")
        self.assertTrue(quick_targets["evaluate_before_filtering"])
        self.assertTrue(quick_targets["beyond_top1"])

        # medium: qualitative representative routes, diverse candidates, multi-seed stability, domain-agnostic
        med = briefs["medium"][1]["effort_guidance"]
        self.assertIn("representative complementary methods, models, or routes", med)
        self.assertIn("multiple distinct seeds", med)
        self.assertIn("representative batch of candidates", med)
        self.assertIn("top-performing and representatively diverse candidates", med)
        self.assertIn("targeted controls or ablations", med)
        self.assertIn("evaluate before filtering", med)
        self.assertIn("explicitly requests scale", med)
        self.assertNotIn(">=50", med)
        self.assertNotIn(">=3 distinct", med)
        for domain_term in ("protein", "macrocycle", "enzyme", "receptor MSA"):
            self.assertNotIn(domain_term, med.lower())
        med_targets = v6_goal.effort_targets_for("medium")
        self.assertTrue(med_targets["multi_seed"])
        self.assertTrue(med_targets["beyond_top1"])
        self.assertTrue(med_targets["evaluate_before_filtering"])

        # deep: qualitative broad coverage of routes/stochasticity/disagreement + convergence, domain-agnostic
        deep = briefs["deep"][1]["effort_guidance"]
        self.assertIn("broader coverage of substantively distinct routes, stochasticity, and model disagreements", deep)
        self.assertIn("converge once accumulated evidence stabilizes", deep)
        self.assertIn("high-scoring candidates, representatives from distinct routes, and candidates where models clearly disagree", deep)
        self.assertIn("consensus across independent methods, cross-seed stability, and necessary ablations", deep)
        self.assertIn("under which conditions conclusions hold", deep)
        self.assertIn("Evaluate before filtering", deep)
        self.assertIn("requests specific scale", deep)
        self.assertNotIn(">=100", deep)
        self.assertNotIn(">6 distinct", deep)
        for domain_term in ("protein", "macrocycle", "enzyme", "receptor MSA"):
            self.assertNotIn(domain_term, deep.lower())
        deep_targets = v6_goal.effort_targets_for("deep")
        self.assertTrue(deep_targets["multi_seed"])
        self.assertTrue(deep_targets["beyond_top1"])
        self.assertTrue(deep_targets["evaluate_before_filtering"])

        # 3) Compact paginated delivery preserves effort_guidance intact while staying within brief_bytes
        deep_study, deep_brief = briefs["deep"]
        oversized = dict(deep_brief)
        oversized["goal"] = deep_brief["goal"] + (" Extended experimental specification." * 250)
        full, delivered = v62_lead.deliver(deep_study.conn, oversized, 8192)
        self.assertIn("full_brief_ref", delivered)
        self.assertEqual(delivered.get("effort_guidance"), deep)
        wire = v6_native.PREFIX + store._j(delivered)
        self.assertLessEqual(len(wire.encode("utf-8")), 8192)
        self.assertEqual(full.get("effort_guidance"), deep)


if __name__ == "__main__":
    unittest.main()
