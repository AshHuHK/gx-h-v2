"""Step 8B acceptance suite: unified entry, hypothesis relations, recipes, verification read cleanup, and decision_delta."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v6.export import capture
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.jobs import verification
from gx_core.p0 import (
    catalog_resources,
    consumption_gate,
    cross_run_rsi,
    evidence_audit_closeout,
    object_envelope,
    prerequisites,
    research_report,
    response_attribution,
    root_delivery,
    roots as p0_roots,
    sci_verification,
    v624_operations,
    v62_lead,
    v62_rounds,
    v62_sources,
    v6_claims,
    v6_decisions,
    v6_goal,
    v6_graph,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store

STEP8A_RESULTS = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/step8a-medium-blind-oauth-20261216"
)
STEP8A_MAIN_DB = STEP8A_RESULTS / "state_main" / "gx.db"
STEP8A_CTRL_DB = STEP8A_RESULTS / "state_control" / "gx.db"


class TestStep8BUnifiedEntryAndScienceLoops(unittest.TestCase):
    def test_01_ws0_claim_hypothesis_refs_and_decision_hypothesis_relations(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "ws0_hyp_rel"
            with ResearchStudy(work) as s:
                # Open two explicit competing branches -> auto-registers H1 and H2
                rec1 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open H1 and H2 for targeted relation testing.",
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:b_h1",
                                    "hypothesis": "H1: calibration drift causes offset",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                                },
                                {
                                    "op": "open_branch",
                                    "branch": "local:b_h2",
                                    "hypothesis": "H2: true step change causes offset",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "open-h1-h2",
                )
                b1 = rec1["aliases"]["local:b_h1"]
                b2 = rec1["aliases"]["local:b_h2"]
                h1_ref = f"{v6_graph.auto_branch_hypothesis_id(s.run_id, b1)}@1"
                h2_ref = f"{v6_graph.auto_branch_hypothesis_id(s.run_id, b2)}@1"
                mat_ref = s.materials[0]

                # Add an observation so Lead wakes at a new cursor
                obs_ref = ArtifactService(s.conn).put(
                    run_id=s.run_id,
                    content=json.dumps({"delta": 0.42}),
                    kind="observation",
                    media_type="application/json",
                    put_by="test",
                    origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s.conn, s.run_id, obs_ref, source="obs-1")
                lead2 = s.next_actor("run")

                # 1) gx_stage_claim with explicit hypothesis_refs targeting ONLY H1
                staged = s.call(
                    lead2,
                    v6_native.STAGE,
                    {
                        "statement": "Current evidence is insufficient to confirm H1 under control conditions.",
                        "level": "insufficient",
                        "scope": "control calibration series",
                        "criteria": "Independent control replication agrees with the baseline model.",
                        "limitations": "single observation",
                        "rationale": "Measured observation requires independent replication before confirming H1.",
                        "evidence_refs": [obs_ref],
                        "hypothesis_refs": [h1_ref],
                    },
                    "stage-h1-insufficient",
                )
                claim_ref = staged["claim_ref"]
                staged_doc = ArtifactService(s.conn).read_json(claim_ref)
                self.assertEqual(staged_doc["claim"].get("hypothesis_refs"), [h1_ref])

                # Reject unknown hypothesis_ref in gx_stage_claim
                with self.assertRaises(SchemaInvalid) as bad_claim_hr:
                    s.call(
                        lead2,
                        v6_native.STAGE,
                        {
                            "statement": "Bad ref test",
                            "level": "insufficient",
                            "scope": "test",
                            "criteria": "none",
                            "limitations": "none",
                            "rationale": "test",
                            "evidence_refs": [obs_ref],
                            "hypothesis_refs": ["hyp_nonexistent_000000000000@1"],
                        },
                        "stage-bad-hr",
                    )
                self.assertEqual(bad_claim_hr.exception.details.get("reason"), "unknown_hypothesis_ref")

                # 2) Adopt decision carrying lightweight decision.hypothesis_relations targeting ONLY H2
                before_ev = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                rec2 = s.call(
                    lead2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "resolve",
                            "rationale": "Record H2 directional support from obs_ref while H1 claim is staged.",
                            "evidence_refs": [obs_ref, mat_ref],
                            "hypothesis_relations": [
                                {
                                    "hypothesis_ref": h2_ref,
                                    "relation": "supports",
                                    "evidence_refs": [obs_ref],
                                    "scope": "control calibration series",
                                    "note": "Step change aligns with obs-1",
                                }
                            ],
                            "ops": [],
                        }
                    },
                    "decide-h2-rel",
                )
                after_ev = rec2["event_id"]

                # Before rec2: H2 has NO directional assessment (strict cursor isolation)
                exp_before = {h["hypothesis_ref"]: h for h in object_envelope.project_hypotheses_for_export(s.conn, s.run_id, as_of_seq=before_ev)}
                self.assertEqual(exp_before[h2_ref]["directional_assessments"], [])

                # After rec2: H2 has lead_decision_relation (`supported`), H1 still unassessed until claim adopted
                exp_after = {h["hypothesis_ref"]: h for h in object_envelope.project_hypotheses_for_export(s.conn, s.run_id, as_of_seq=after_ev)}
                self.assertEqual(exp_after[h2_ref]["derived_evidence_standing"], "supported")
                self.assertEqual(len(exp_after[h2_ref]["directional_assessments"]), 1)
                self.assertEqual(exp_after[h2_ref]["directional_assessments"][0]["source"], "lead_decision_relation")
                self.assertEqual(exp_after[h1_ref]["directional_assessments"], [])

                # Adopt the staged claim for H1 at close -> H1 becomes contradicted, H2 stays supported!
                obs2_ref = ArtifactService(s.conn).put(
                    run_id=s.run_id,
                    content=json.dumps({"delta": 0.44}),
                    kind="observation",
                    media_type="application/json",
                    put_by="test",
                    origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s.conn, s.run_id, obs2_ref, source="obs-2")
                lead3 = s.next_actor("run")
                # Reject decision.hypothesis_relations with invisible evidence_ref
                with self.assertRaises(ScopeDenied) as bad_ev:
                    s.call(
                        lead3,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "mode": "resolve",
                                "rationale": "Bad ref",
                                "evidence_refs": [obs2_ref],
                                "hypothesis_relations": [
                                    {
                                        "hypothesis_ref": h1_ref,
                                        "relation": "challenges",
                                        "evidence_refs": ["gxa_unseen_secret_ref"],
                                        "scope": "control",
                                    }
                                ],
                                "ops": [],
                            }
                        },
                        "decide-bad-rel-ev",
                    )
                self.assertEqual(bad_ev.exception.details.get("reason"), "evidence_ref_not_visible")

                # Stage claim on lead3 targeting ONLY H1 and adopt at close -> H1 gets v6_claim, H2 stays supported!
                staged3 = s.call(
                    lead3,
                    v6_native.STAGE,
                    {
                        "statement": "Current evidence is insufficient to confirm H1 under control conditions.",
                        "level": "insufficient",
                        "scope": "control calibration series",
                        "criteria": "Independent control replication agrees with the baseline model.",
                        "limitations": "two observations only",
                        "rationale": "Measured observations require independent replication before confirming H1.",
                        "evidence_refs": [obs_ref, obs2_ref],
                        "hypothesis_refs": [h1_ref],
                    },
                    "stage-h1-lead3",
                )
                claim_ref3 = staged3["claim_ref"]
                rec_close = s.call(
                    lead3,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Close with staged claim targeting H1.",
                            "evidence_refs": [obs_ref, obs2_ref, mat_ref],
                            "ops": [
                                {
                                    "op": "close_run",
                                    "reason": "H1 evaluated and H2 supported.",
                                    "unresolved": [],
                                    "claim_refs": [claim_ref3],
                                }
                            ],
                        }
                    },
                    "close-with-claim",
                )
                self.assertEqual(rec_close["task_status"], "ACCEPTED")
                exp_final = {h["hypothesis_ref"]: h for h in object_envelope.project_hypotheses_for_export(s.conn, s.run_id)}
                self.assertEqual(exp_final[h1_ref]["derived_evidence_standing"], "undetermined")
                self.assertEqual(exp_final[h1_ref]["directional_assessments"][0]["source"], "v6_claim")
                self.assertEqual(exp_final[h2_ref]["derived_evidence_standing"], "supported")
                self.assertEqual(exp_final[h2_ref]["directional_assessments"][0]["source"], "lead_decision_relation")

    def test_02_ws0_ws2_recipes_3field_save_4cell_matrix_and_cross_run_candidates(self):
        # 1) Schema shrunk from 8 -> 3 required fields
        save_spec = contracts.native_goal_tool_spec("gx_save_recipe")
        self.assertEqual(save_spec["inputSchema"]["required"], ["title", "nodes", "inputs"])

        # 2) Verify 4-cell matrix & cross-run candidate projection on real Step 8A Arm A/C DB when available
        if STEP8A_MAIN_DB.exists():
            conn = self.enterContext(closing(sqlite3.connect(f"file:{STEP8A_MAIN_DB}?mode=ro&immutable=1", uri=True)))
            conn.row_factory = sqlite3.Row
            closed_runs = [
                r["run_id"]
                for r in conn.execute("SELECT run_id FROM v6_goals WHERE status='CLOSED' ORDER BY rowid").fetchall()
            ]
            self.assertGreaterEqual(len(closed_runs), 2)
            arm_a, arm_c = closed_runs[0], closed_runs[1]

            # Cross-run candidate projection for Arm C sees candidates from closed Arm A (never from itself!)
            cands_for_c = v6_recipes.visible_candidates(conn, arm_c)
            self.assertTrue(cands_for_c, "Expected cross-run candidate recipes from closed Arm A")
            self.assertTrue(all(c["source_run"] != arm_c for c in cands_for_c))
            # Never leaks prior conclusion prose or raw data payloads
            for c in cands_for_c:
                card = c["card"]
                self.assertEqual(card["kind"], "recipe")
                self.assertTrue(str(card.get("reference") or "").startswith("candidate:") or c.get("source_run") == arm_a)
                self.assertNotIn("conclusion", card)
                self.assertNotIn("raw_bytes", card)
                self.assertTrue(c["definition"].get("steps"))
                self.assertTrue(card.get("inputs"))

            # Verify Arm A/C recipe extraction 4-cell matrix (plain/enriched x internal recovery vs explicit external control)
            nodes_a = conn.execute(
                "SELECT node_id, spec_json, result_ref FROM v6_nodes WHERE run_id=? AND status='SUCCEEDED' ORDER BY rowid",
                (arm_a,),
            ).fetchall()
            by_nid = {r["node_id"]: (json.loads(r["spec_json"]), r["result_ref"]) for r in nodes_a}
            chain = None
            for nid, (spec, _) in by_nid.items():
                for dep in spec.get("inputs") or ():
                    if dep in by_nid:
                        chain = (dep, nid)
                        break
                    for p_nid, (_, p_ref) in by_nid.items():
                        if p_ref and dep == p_ref and p_nid != nid:
                            chain = (p_nid, nid)
                            break
                    if chain:
                        break
                if chain:
                    break
            self.assertIsNotNone(chain, "Expected a 2-node chain in Arm A")
            prod_nid, cons_nid = chain
            prod_spec, prod_ref = by_nid[prod_nid]
            cons_spec, _ = by_nid[cons_nid]
            ext_inputs = {}
            for idx_r, ref in enumerate(prod_spec.get("inputs") or ()):
                if ref not in by_nid and ref not in ext_inputs.values():
                    ext_inputs[f"raw_{idx_r}"] = ref
            for idx_r, ref in enumerate(cons_spec.get("inputs") or ()):
                if ref != prod_nid and ref != prod_ref and ref not in by_nid and ref not in ext_inputs.values():
                    ext_inputs[f"spec_{idx_r}"] = ref

            node_list = [{"slot": "step1", "node_id": prod_nid}, {"slot": "step2", "node_id": cons_nid}]
            ext_list = [{"name": k, "artifact_ref": v} for k, v in ext_inputs.items()]

            # Cell A & B: 3-field plain save recovers internal edge (and enriched mode with decision_point)
            defn_plain, _ = v6_recipes.prepare(
                conn,
                arm_a,
                {"title": "2-step chain", "nodes": node_list, "inputs": ext_list},
            )
            self.assertEqual(defn_plain["schema"], "gx.research-recipe/1")
            step2_inputs = defn_plain["steps"][1]["inputs"]
            self.assertTrue(
                any(isinstance(x, dict) and x.get("step") == "step1" for x in step2_inputs),
                f"Expected internal edge in plain 3-field prepare: {step2_inputs}",
            )
            # Cell C & D: Explicit external control overrides automatic internal recovery!
            if prod_ref and prod_ref in (cons_spec.get("inputs") or ()):
                ext_ctrl_list = [*ext_list, {"name": "explicit_upstream", "artifact_ref": prod_ref}]
                defn_ctrl, _ = v6_recipes.prepare(
                    conn,
                    arm_a,
                    {"title": "Explicit external override", "nodes": node_list, "inputs": ext_ctrl_list},
                )
                ctrl_inputs = defn_ctrl["steps"][1]["inputs"]
                self.assertTrue(
                    any(isinstance(x, dict) and x.get("input") == "explicit_upstream" for x in ctrl_inputs),
                    f"Expected explicit external input override: {ctrl_inputs}",
                )

            # Instantiate a projected candidate into Arm C with site-neutral questions (no old site name contamination)
            cand = cands_for_c[0]
            mat_c = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (arm_c,)).fetchone()[0])["files"]
            mat_by_role = {m.get("role"): m["artifact_ref"] for m in mat_c if m.get("role") and m.get("artifact_ref")}
            bind_map = {}
            for idx_i, (inp_name, inp_meta) in enumerate(cand["card"]["inputs"].items()):
                bind_map[inp_name] = mat_by_role.get(inp_name) or mat_c[min(idx_i, len(mat_c) - 1)]["artifact_ref"]
            inst = v6_recipes.instantiate(
                conn,
                arm_c,
                {
                    "recipe": cand["reference"],
                    "digest": cand["digest"],
                    "branch": "local:reuse_test",
                    "prefix": "reused",
                    "inputs": bind_map,
                },
            )
            self.assertTrue(inst["ops"])
            self.assertTrue(inst.get("candidate_only"))
            self.assertEqual(inst.get("source_run_id"), arm_a)
            self.assertEqual(inst.get("unknown_curation_fields"), ["id_alignment", "missing_values", "units"])
            for op in inst["ops"]:
                q = op.get("question", "")
                self.assertNotIn("alpha", q.lower())
                self.assertNotIn("beta", q.lower())

    def test_03_ws1_unified_entry_bare_subjects_guards_and_zero_raw_diagnostics(self):
        # 1) Root tools live in contracts.root_tools (outside native_goal_tools) and roots.WORKER_TOOLS uses them
        self.assertEqual(contracts.root_tool_names(), ["gx_read_artifact", "gx_task_context"])
        for rname in ("gx_task_context", "gx_read_artifact"):
            self.assertNotIn(rname, contracts.native_goal_tool_names())
        self.assertEqual(p0_roots.WORKER_TOOLS[0]["name"], "gx_task_context")
        self.assertEqual(p0_roots.WORKER_TOOLS[1]["name"], "gx_read_artifact")

        # 2) v6_revision.schema.json has 2-node local:step_1 -> local:step_2 example; gx_read_source fixes JSON claim
        desc = contracts.compact_decision_description(named_inputs=True)
        self.assertIn("local:step_1", desc)
        self.assertIn("local:step_2", desc)
        read_src_desc = contracts.native_goal_tool_spec("gx_read_source")["description"]
        self.assertIn("Use gx_read_artifact for ordinary JSON attachments", read_src_desc)

        # 3) Single-pass draft subject resolution: bare branch, node, intent across typed slots (never touches params/text)
        mem = self.enterContext(closing(sqlite3.connect(":memory:")))
        mem.executescript(
            """
            CREATE TABLE v6_branches(run_id TEXT, branch_id TEXT);
            CREATE TABLE v6_nodes(run_id TEXT, node_id TEXT);
            CREATE TABLE events(run_id TEXT, subject_kind TEXT, subject_id TEXT);
            INSERT INTO v6_branches VALUES('r1', 'branch_existing_1');
            """
        )
        draft = {
            "rationale": "Run alpha_step1 then alpha_step2 on route_a without altering text.",
            "ops": [
                {"op": "open_branch", "branch": "route_a", "budget_limits": {"job_submissions": 2}},
                {"op": "open_intent", "intent": "cause_a", "question": "Check route_a"},
                {
                    "op": "add_node",
                    "branch": "route_a",
                    "node": "alpha_step1",
                    "capability": "series@1",
                    "inputs": ["gxa_raw1"],
                    "parameters": {"tag": "alpha_step1", "branch": "route_a"},
                    "question": "Compute alpha_step1",
                },
                {
                    "op": "add_node",
                    "branch": "route_a",
                    "node": "alpha_step2",
                    "capability": "compare@1",
                    "depends_on": ["alpha_step1"],
                    "inputs": ["alpha_step1", "gxa_spec1"],
                    "question": "Compare alpha_step1 output",
                },
                {"op": "bind_intent", "intent": "cause_a", "revision": 1, "nodes": ["alpha_step1", "alpha_step2"]},
            ],
            "reconsider_when": [
                {"event": "job_settled", "subject_ref": "alpha_step2"},
                {"event": "evidence_added", "subject_ref": "run"},
            ],
            "adopt_governing_versions": [
                {"role": "criteria", "artifact_ref": "gxa_spec1", "branch": "route_a"},
            ],
        }
        orig_copy = deepcopy(draft)
        src_idx: dict[str, int] = {}
        prepped = v624_operations.prepare_shorthand(mem, "r1", draft, working_plan_policy=True, source_indices_out=src_idx)
        # Original request is never mutated
        self.assertEqual(draft, orig_copy)
        # Typed slots resolved
        self.assertEqual(prepped["ops"][0]["branch"], "local:route_a")
        self.assertEqual(prepped["ops"][1]["intent"], "local:cause_a")
        self.assertEqual(prepped["ops"][2]["branch"], "local:route_a")
        self.assertEqual(prepped["ops"][2]["node"], "local:alpha_step1")
        self.assertEqual(prepped["ops"][3]["branch"], "local:route_a")
        self.assertEqual(prepped["ops"][3]["node"], "local:alpha_step2")
        self.assertEqual(prepped["ops"][3]["depends_on"], ["local:alpha_step1"])
        self.assertEqual(prepped["ops"][3]["inputs"], ["local:alpha_step1", "gxa_spec1"])
        self.assertEqual(prepped["ops"][4]["intent"], "local:cause_a")
        self.assertEqual(prepped["ops"][4]["nodes"], ["local:alpha_step1", "local:alpha_step2"])
        self.assertEqual(prepped["reconsider_when"][0]["subject_ref"], "local:alpha_step2")
        self.assertEqual(prepped["reconsider_when"][1]["subject_ref"], "run")
        self.assertEqual(prepped["adopt_governing_versions"][0]["branch"], "local:route_a")
        # Free text & parameters are strictly untouched
        self.assertEqual(prepped["rationale"], orig_copy["rationale"])
        self.assertEqual(prepped["ops"][2]["parameters"], {"tag": "alpha_step1", "branch": "route_a"})
        self.assertEqual(prepped["ops"][2]["question"], "Compute alpha_step1")
        # source_indices_out tracks open_branch, open_intent, and add_node
        self.assertEqual(src_idx, {"local:route_a": 0, "local:cause_a": 1, "local:alpha_step1": 2, "local:alpha_step2": 3})

        # 4) Guards: reject persisted-ID-shaped bare names, existing IDs, 'run', empty 'local:', and duplicates
        for bad_op, expected_reason in (
            ({"op": "add_node", "node": "node_abc123", "capability": "s@1"}, "invalid_local_subject_name"),
            ({"op": "open_branch", "branch": "branch_existing_1", "budget_limits": {"job_submissions": 1}}, "invalid_local_subject_name"),
            ({"op": "open_branch", "branch": "gxa_12345", "budget_limits": {"job_submissions": 1}}, "invalid_local_subject_name"),
            ({"op": "open_intent", "intent": "local:   ", "question": "Q"}, "invalid_local_subject_name"),
            ({"op": "open_branch", "branch": "run", "budget_limits": {"job_submissions": 1}}, "invalid_local_subject_name"),
        ):
            with self.subTest(bad_op=bad_op), self.assertRaises(SchemaInvalid) as err:
                v624_operations.prepare_shorthand(mem, "r1", {"rationale": "x", "ops": [bad_op]})
            self.assertEqual(err.exception.details.get("reason"), expected_reason)

        with self.assertRaises(SchemaInvalid) as dup_err:
            v624_operations.prepare_shorthand(
                mem,
                "r1",
                {
                    "rationale": "dup",
                    "ops": [
                        {"op": "add_node", "node": "step1", "capability": "s@1"},
                        {"op": "add_node", "node": "local:step1", "capability": "s@1"},
                    ],
                },
            )
        self.assertEqual(dup_err.exception.details.get("reason"), "duplicate_local_subject_name")

        # 5) Implicit branch off-by-one pinpoint preserves container-projected public_field!
        shifted = {
            "ops": [
                {"op": "open_branch", "branch": "local:measurement-branch", "budget_limits": {"job_submissions": 1}},
                {"op": "add_node", "node": "local:n0", "capability": "s@1"},
            ]
        }
        err_shifted = SchemaInvalid(
            "bad unknown key",
            details={"field": "ops[1].parameters.secret_key", "public_field": "ops[1].parameters", "reason": "invalid_parameter"},
        )
        pinned = prerequisites.pinpoint_op_field(
            shifted, err_shifted, source_indices={"local:n0": 0},
        )
        self.assertEqual(pinned.details["field"], "ops[0].parameters.secret_key")
        self.assertEqual(pinned.details["public_field"], "ops[0].parameters")

        # 6) Read descriptor & zero-raw-value diagnostic_json (<=1024B)
        self.assertEqual(v62_sources.read_descriptor("a.json", origin="UPLOAD")["read_with"], "gx_read_artifact")
        self.assertEqual(v62_sources.read_descriptor("a.json", origin="JOB_OUTPUT")["read_with"], "gx_read_source")
        proof_desc = v62_sources.read_descriptor(None, kind="sci_verification_receipt", proof_only=True)
        self.assertEqual(proof_desc["read_with"], "proof_only")
        self.assertIn("summary_location", proof_desc)

        secret_val = "TOP_SECRET_PARAMETER_VALUE_XYZ987"
        diag_raw = response_attribution._diagnostic(
            {
                "path": "v6_native",
                "code": "SCHEMA_INVALID",
                "details": {
                    "field": "ops[0].parameters.unknown_secret_key",
                    "reason": "invalid_local_subject_name",
                },
            },
            "SCHEMA_INVALID",
            {"decision": {"rationale": secret_val, "ops": [{"op": "add_node"}], "custom_extra": secret_val}},
        )
        self.assertLessEqual(len(diag_raw.encode("utf-8")), 1024)
        self.assertNotIn(secret_val, diag_raw)
        self.assertNotIn("unknown_secret_key", diag_raw)
        diag = json.loads(diag_raw)
        self.assertEqual(diag["reason"], "invalid_local_subject_name")
        self.assertEqual(diag["field"], "ops[0].parameters")
        self.assertIn("rejected_shape", diag)
        self.assertEqual(diag["rejected_shape"]["unknown_keys"], 1)
        self.assertLessEqual(len(json.dumps(diag["rejected_shape"], separators=(",", ":")).encode("utf-8")), 256)

    def test_04_ws2_additive_contract_migration_on_real_archived_db(self):
        if not STEP8A_MAIN_DB.exists():
            self.skipTest("Step 8A main DB not present")
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "gx_copy.db"
            shutil.copy2(STEP8A_MAIN_DB, dst)
            conn = self.enterContext(closing(store.open_store(dst)))
            info = store.ensure_schema(conn)
            self.assertIn(info, ("current", "resynced"))
            pinned = conn.execute("SELECT contract_sha256 FROM runs ORDER BY rowid LIMIT 1").fetchone()[0]
            installed = contracts.contract_digest()["__combined__"]
            self.assertTrue(store.contract_pin_matches(conn, pinned, installed))

    def test_05_ws3_verification_unification_delta_adverse_and_real_telemetry(self):
        # 1) Single-source receipt primitives & zero p0 imports in jobs/verification.py
        self.assertIs(consumption_gate.receipts_at, verification.receipts_at)
        self.assertIs(consumption_gate.read_receipt_summary, verification.read_receipt_summary)
        verif_src = Path(verification.__file__).read_text(encoding="utf-8")
        self.assertNotIn("consumption_gate", verif_src)
        self.assertNotIn("evidence_audit_closeout", verif_src)

        # 2) evidence_audit_closeout preserves legacy column fallback, unreadable->UNASSESSED, and excludes skip rows
        mem = self.enterContext(closing(sqlite3.connect(":memory:")))
        mem.row_factory = sqlite3.Row
        consumption_gate.ensure_tables(mem)
        mem.executescript(
            """
            CREATE TABLE jobs(job_id TEXT PRIMARY KEY, run_id TEXT, capability_id TEXT, capability_version TEXT, status TEXT, outcome_json TEXT);
            CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, subject_id TEXT, new_state TEXT, payload_json TEXT);
            """
        )
        mem.execute(
            "INSERT INTO jobs VALUES('j_skip', 'r1', 'lit', '1', 'SUCCEEDED', ?)",
            (json.dumps({"verification_skip": {"applicable": False, "reason": "non_structural"}}),),
        )
        mem.execute("INSERT INTO jobs VALUES('j_legacy', 'r1', 'fold', '1', 'SUCCEEDED', '{}')")
        mem.execute("INSERT INTO jobs VALUES('j_bad', 'r1', 'fold', '1', 'SUCCEEDED', '{}')")
        mem.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_legacy','r1','fold@1','gxa_r1','sha1','CONTRADICTED',1,2,1,'op1','{}','2026-01-01')"
        )
        mem.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_bad','r1','fold@1','gxa_r2','sha2','VERIFIED',1,0,0,'op1','not-json','2026-01-01')"
        )
        loaded = evidence_audit_closeout._load_sci_receipts_by_job(mem, "r1")
        self.assertNotIn("j_skip", loaded)  # Skip rows strictly separated from receipt rows!
        self.assertEqual(loaded["j_legacy"]["chiral_inversion_count"], 2)
        self.assertEqual(loaded["j_legacy"]["receptor_mutation_count"], 1)
        self.assertEqual(loaded["j_legacy"]["overall_verdict"], "CONTRADICTED")
        self.assertEqual(loaded["j_bad"]["overall_verdict"], "UNASSESSED")

        # 3) Single-call verification invariant on v2 export (no duplicate project_run_verification_states calls!)
        if STEP8A_MAIN_DB.exists():
            conn = self.enterContext(closing(sqlite3.connect(f"file:{STEP8A_MAIN_DB}?mode=ro&immutable=1", uri=True)))
            conn.row_factory = sqlite3.Row
            rid_a = conn.execute("SELECT run_id FROM v6_goals WHERE status='CLOSED' ORDER BY rowid LIMIT 1").fetchone()[0]
            with tempfile.TemporaryDirectory() as out_dir:
                (Path(out_dir) / "artifacts").symlink_to(STEP8A_MAIN_DB.parent / "artifacts")
                orig_fn = verification.project_run_verification_states
                load_fact_calls = 0
                total_calls = 0

                def _counting(*args, **kwargs):
                    nonlocal load_fact_calls, total_calls
                    total_calls += 1
                    if kwargs.get("jobs_by_id") is not None:
                        load_fact_calls += 1
                    return orig_fn(*args, **kwargs)

                with patch.object(verification, "project_run_verification_states", side_effect=_counting):
                    research_report.export(
                        conn, rid_a, Path(out_dir), {}, export_policy=research_report.REPORT_EXPORT_POLICY_V2
                    )
                # 1 call for v2_export fact pack (shared by jobs[] + hypotheses + project_hypotheses)
                # + at most 1 call inside evidence_audit_closeout._load_sci_receipts_by_job (zero duplicate SQL!).
                self.assertEqual(load_fact_calls, 1)
                self.assertLessEqual(total_calls, 2)

        # 4) decision_delta: adverse_verification priority-0, tight offer_refs (ZERO unrelated succeeded refs!),
        #    C@521 gap dedup, REUSED/retracted/redacted-module non-firing, and clean Arm B -> 0 offers!
        snap_adv = {
            "scope": "run",
            "goal_version": 1,
            "evidence_refs": ["gxa_bad", "gxa_good", "gxa_rep"],
            "branches": [
                {"branch_id": "b_bad", "status": "OPEN", "hypothesis": "H_bad"},
                {"branch_id": "b_good", "status": "OPEN", "hypothesis": "H_good"},
                {"branch_id": "b_mod", "status": "OPEN", "spec": {"module_instance_id": "m1"}},
            ],
            "nodes": [
                {
                    "node_id": "n_bad",
                    "job_id": "j_bad",
                    "branch_id": "b_bad",
                    "status": "SUCCEEDED",
                    "result_ref": "gxa_bad",
                    "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
                },
                {
                    "node_id": "n_bad_reused",
                    "job_id": "j_bad",
                    "branch_id": "b_bad",
                    "status": "REUSED",
                    "result_ref": "gxa_bad",
                    "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
                },
                {
                    "node_id": "n_good",
                    "job_id": "j_good",
                    "branch_id": "b_good",
                    "status": "SUCCEEDED",
                    "result_ref": "gxa_good",
                    "verification": {"overall_verdict": "VERIFIED", "retracted": False},
                },
                {
                    "node_id": "n_mod_bad",
                    "job_id": "j_mod",
                    "branch_id": "b_mod",
                    "status": "SUCCEEDED",
                    "result_ref": "gxa_bad",
                    "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
                },
            ],
            "trigger": {
                "since_cursor": 10,
                "through_cursor": 20,
                "changes": [
                    {"event_id": 15, "event": "v6.node.settled", "node_id": "n_bad", "status": "SUCCEEDED", "result_ref": "gxa_bad"},
                    {"event_id": 16, "event": "v6.node.settled", "node_id": "n_bad_reused", "status": "REUSED", "result_ref": "gxa_bad"},
                    {"event_id": 17, "event": "v6.node.settled", "node_id": "n_good", "status": "SUCCEEDED", "result_ref": "gxa_good"},
                    {"event_id": 18, "event": "v6.node.settled", "node_id": "n_mod_bad", "status": "SUCCEEDED", "result_ref": "gxa_bad"},
                ],
            },
        }
        d_adv = v62_rounds.decision_delta(snap_adv, since_cursor=10)
        self.assertEqual(d_adv["changed_items"][0]["kind"], "adverse_verification")
        self.assertEqual(d_adv["changed_items"][0]["priority"], 0)
        self.assertEqual(d_adv["summary"]["adverse_verification_count"], 1)
        self.assertEqual(d_adv["summary"]["manual_counterevidence_count"], 0)
        self.assertEqual(d_adv["summary"]["priority_zero_count"], 1)
        self.assertEqual(len(d_adv["generative_offers"]), 1)
        off = d_adv["generative_offers"][0]
        self.assertEqual(off["kind"], "reassess_after_adverse_or_failure")
        # Tight offer_refs: ONLY triggering adverse ref gxa_bad, NEVER unrelated succeeded gxa_good!
        self.assertEqual(off["evidence_refs"], ["gxa_bad"])
        self.assertNotIn("gxa_good", off["evidence_refs"])

        # Trimmed decision_delta preserves bounded trigger evidence_refs on offer when offer survives trim
        pkt = {"full_brief_ref": "gxa_full", "decision_delta": deepcopy(d_adv)}
        v62_lead._trim_decision_delta(pkt, 2000)
        self.assertEqual(pkt["decision_delta"]["generative_offers"][0].get("evidence_refs"), ["gxa_bad"])

        # Same-report gap dedup (C@521): identical gap in open_gaps and preview.gaps counted ONCE
        snap_gap = {
            "scope": "run",
            "goal_version": 1,
            "evidence_refs": ["gxa_rep"],
            "research_progress": {"open_gaps": [{"question": "Need calibration check on sensor 2"}]},
            "module_reports": [{"report_ref": "gxa_rep", "module_instance_id": "m1"}],
            "module_report_index": [
                {
                    "report_ref": "gxa_rep",
                    "researcher_message": {"gaps": ["  Need calibration check   on sensor 2  "]},
                }
            ],
            "trigger": {
                "since_cursor": 1,
                "through_cursor": 5,
                "changes": [{"event_id": 4, "event": "v62.report.released", "subject_ref": "gxa_rep", "module_instance_id": "m1"}],
            },
        }
        d_gap = v62_rounds.decision_delta(snap_gap, since_cursor=1)
        self.assertEqual(len(d_gap["generative_offers"]), 1)
        self.assertIn("1 explicit open gap(s) recorded", d_gap["generative_offers"][0]["why_unresolved"])

        # Clean Arm B control: all VERIFIED, single open branch, zero gaps -> 0 offers!
        snap_clean = {
            "scope": "run",
            "goal_version": 1,
            "evidence_refs": ["gxa_good"],
            "branches": [{"branch_id": "b_good", "status": "OPEN", "hypothesis": "H_good"}],
            "nodes": [
                {
                    "node_id": "n_good",
                    "job_id": "j_good",
                    "branch_id": "b_good",
                    "status": "SUCCEEDED",
                    "result_ref": "gxa_good",
                    "verification": {"overall_verdict": "VERIFIED", "retracted": False},
                }
            ],
            "trigger": {
                "since_cursor": 1,
                "through_cursor": 5,
                "changes": [{"event_id": 4, "event": "v6.node.settled", "node_id": "n_good", "status": "SUCCEEDED", "result_ref": "gxa_good"}],
            },
        }
        d_clean = v62_rounds.decision_delta(snap_clean, since_cursor=1)
        self.assertEqual(d_clean["generative_offers"], [])

        # 5) Real Step 8A 3-arm DB verification: 12/12 p0_root_deliveries SHA match + telemetry replay
        for db_path in (STEP8A_MAIN_DB, STEP8A_CTRL_DB):
            if not db_path.exists():
                continue
            rconn = self.enterContext(closing(sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)))
            rconn.row_factory = sqlite3.Row
            for r in rconn.execute("SELECT run_id FROM runs ORDER BY rowid"):
                tel = v62_rounds.summarize_delta_telemetry(rconn, r["run_id"])
                self.assertIn("offers_dispatched", tel)
                self.assertIn("offers_acknowledged", tel)
                self.assertEqual(tel["offers_dispatched"], tel["offers_delivered"])
                self.assertLessEqual(tel["offers_acknowledged"], tel["offers_dispatched"])

    def test_06_step8a_real_replay_savepoint_receipts_and_tool_refusals(self):
        # 1) Exact replay of real Step 8A Arm A@283, Arm C@440, Arm C@521, and clean Arm B
        if STEP8A_MAIN_DB.exists() and STEP8A_CTRL_DB.exists():
            mconn = self.enterContext(closing(sqlite3.connect(f"file:{STEP8A_MAIN_DB}?mode=ro&immutable=1", uri=True)))
            mconn.row_factory = sqlite3.Row
            by_cur = {}
            for r in mconn.execute("SELECT run_id, event_cursor, snapshot_json FROM research_contexts ORDER BY rowid"):
                snap = json.loads(r["snapshot_json"])
                if snap.get("scope") != "run":
                    continue
                sc = (snap.get("trigger") or {}).get("since_cursor", 0)
                by_cur[(r["run_id"], r["event_cursor"])] = v62_rounds.decision_delta(snap, since_cursor=sc)

            rids = [r[0] for r in mconn.execute("SELECT run_id FROM v6_goals WHERE status='CLOSED' ORDER BY rowid")]
            arm_a, arm_c = rids[0], rids[1]
            dd_a283 = by_cur[(arm_a, 283)]
            self.assertEqual(dd_a283["summary"]["adverse_verification_count"], 1)
            self.assertEqual(dd_a283["summary"]["manual_counterevidence_count"], 0)
            self.assertEqual(dd_a283["generative_offers"][0]["kind"], "reassess_after_adverse_or_failure")
            self.assertEqual(len(dd_a283["generative_offers"][0]["evidence_refs"]), 1)

            dd_c440 = by_cur[(arm_c, 440)]
            self.assertEqual(dd_c440["summary"]["adverse_verification_count"], 1)
            self.assertEqual(dd_c440["generative_offers"][0]["kind"], "reassess_after_adverse_or_failure")
            self.assertEqual(len(dd_c440["generative_offers"][0]["evidence_refs"]), 1)

            dd_c521 = by_cur[(arm_c, 521)]
            self.assertEqual(dd_c521["summary"]["adverse_verification_count"], 0)
            self.assertEqual(dd_c521["generative_offers"][0]["kind"], "discriminate_or_expand")
            self.assertIn("1 explicit open gap(s) recorded", dd_c521["generative_offers"][0]["why_unresolved"])

            cconn = self.enterContext(closing(sqlite3.connect(f"file:{STEP8A_CTRL_DB}?mode=ro&immutable=1", uri=True)))
            cconn.row_factory = sqlite3.Row
            for r in cconn.execute("SELECT event_cursor, snapshot_json FROM research_contexts ORDER BY rowid"):
                snap = json.loads(r["snapshot_json"])
                if snap.get("scope") != "run":
                    continue
                sc = (snap.get("trigger") or {}).get("since_cursor", 0)
                self.assertEqual(v62_rounds.decision_delta(snap, since_cursor=sc)["generative_offers"], [])

        # 2) SAVEPOINT receipt supersession rollback vs commit safety via verification.receipts_at
        mem = self.enterContext(closing(sqlite3.connect(":memory:", isolation_level=None)))
        mem.row_factory = sqlite3.Row
        consumption_gate.ensure_tables(mem)
        mem.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j1','r1','cap@1','gxa_r1','sha1','VERIFIED',1,0,0,'op1',?,'2026-01-01')",
            (json.dumps({"settlement_event_id": 10}),),
        )
        mem.execute("BEGIN")
        mem.execute("SAVEPOINT sp_replace")
        cols = ", ".join(verification._RECEIPT_COLUMNS)
        mem.execute(f"INSERT INTO p0_sci_verification_receipts_superseded({cols}) SELECT {cols} FROM p0_sci_verification_receipts WHERE job_id='j1'")
        mem.execute(
            "REPLACE INTO p0_sci_verification_receipts VALUES('j1','r1','cap@1','gxa_r2','sha2','CONTRADICTED',1,0,0,'op1',?,'2026-01-02')",
            (json.dumps({"settlement_event_id": 20}),),
        )
        rel_15, args_15 = verification.receipts_at(mem, 15)
        self.assertEqual(mem.execute(f"SELECT overall_scientific_verdict FROM {rel_15} WHERE job_id='j1'", args_15).fetchone()[0], "VERIFIED")
        rel_25, args_25 = verification.receipts_at(mem, 25)
        self.assertEqual(mem.execute(f"SELECT overall_scientific_verdict FROM {rel_25} WHERE job_id='j1'", args_25).fetchone()[0], "CONTRADICTED")
        mem.execute("ROLLBACK TO sp_replace")
        mem.execute("RELEASE sp_replace")
        mem.execute("COMMIT")
        rel_after, args_after = verification.receipts_at(mem, 25)
        self.assertEqual(mem.execute(f"SELECT overall_scientific_verdict FROM {rel_after} WHERE job_id='j1'", args_after).fetchone()[0], "VERIFIED")

        # 3) Unified _project_refusal returns code+field+reason across non-decision GX tools
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "refusal_study"
            with ResearchStudy(work) as s:
                err_proof = ScopeDenied(
                    "Verification receipts are proof-only",
                    details={"field": "ref", "reason": "proof_only_receipt", "read_with": "proof_only",
                             "summary_location": "brief.nodes[].verification"},
                )
                status, out = s.roots._project_refusal("gx_read_artifact", err_proof, "ERROR", {})
                self.assertEqual(status, "SCOPE_DENIED")
                self.assertEqual((out["code"], out["field"], out["reason"], out["read_with"]),
                                 ("SCOPE_DENIED", "ref", "proof_only_receipt", "proof_only"))

                err_json_src = SchemaInvalid(
                    "JSON attachment requires gx_read_artifact",
                    details={"field": "source_ref", "reason": "json_requires_artifact_reader", "read_with": "gx_read_artifact"},
                )
                status2, out2 = s.roots._project_refusal("gx_read_source", err_json_src, "ERROR", {})
                self.assertEqual(status2, "SCHEMA_INVALID")
                self.assertEqual((out2["code"], out2["field"], out2["reason"], out2["read_with"]),
                                 ("SCHEMA_INVALID", "source_ref", "json_requires_artifact_reader", "gx_read_artifact"))

                err_generic = SchemaInvalid("Unclassified tool error", details={"field": "title"})
                status3, out3 = s.roots._project_refusal("gx_save_recipe", err_generic, "ERROR", {})
                self.assertEqual((status3, out3["code"], out3["field"], out3["reason"]),
                                 ("SCHEMA_INVALID", "SCHEMA_INVALID", "title", "unknown_tool_error"))

    def test_07_r01_counterexamples_and_reasons_completeness(self):
        from copy import deepcopy
        from unittest.mock import patch
        from gx_core.p0 import claim_feedback, root_delivery, v6_graph, v6_native

        # 1) WS-1 bare-name ambiguity must be declaration-order independent; explicit local: works in both orders
        for order in (("local: x", "local:x"), ("local:x", "local: x")):
            raw_bare = {
                "mode": "amend",
                "rationale": "check bare ambiguity",
                "evidence_refs": [],
                "reconsider_when": [{"event": "node_settled", "subject_ref": "local:y"}],
                "ops": [
                    {
                        "op": "add_node", "node": order[0], "branch": "branch_1", "capability": "c@1",
                        "inputs": [], "parameters": {}, "depends_on": [], "question": "step A",
                    },
                    {
                        "op": "add_node", "node": order[1], "branch": "branch_1", "capability": "c@1",
                        "inputs": [], "parameters": {}, "depends_on": [], "question": "step B",
                    },
                    {
                        "op": "add_node",
                        "node": "local:y",
                        "branch": "branch_1",
                        "capability": "c@1",
                        "inputs": ["x"],
                        "depends_on": ["x"],
                        "parameters": {"label": "x"},
                        "question": "step Y",
                    },
                ],
            }
            snapshot_before = deepcopy(raw_bare)
            with self.assertRaises(SchemaInvalid) as ctx:
                v624_operations.prepare_shorthand(None, "run_1", raw_bare)
            self.assertEqual(ctx.exception.details.get("reason"), "ambiguous_local_subject_name")
            self.assertEqual(ctx.exception.details.get("field"), "ops[2].inputs[0]")
            self.assertEqual(ctx.exception.details.get("options"), ["local: x", "local:x"])
            self.assertEqual(raw_bare, snapshot_before)

            # Ambiguous bare ref in depends_on (with explicit inputs) reports depends_on[0]
            raw_dep = deepcopy(raw_bare)
            raw_dep["ops"][2]["inputs"] = [order[0]]
            with self.assertRaises(SchemaInvalid) as ctx_dep:
                v624_operations.prepare_shorthand(None, "run_1", raw_dep)
            self.assertEqual(ctx_dep.exception.details.get("reason"), "ambiguous_local_subject_name")
            self.assertEqual(ctx_dep.exception.details.get("field"), "ops[2].depends_on[0]")
            self.assertEqual(ctx_dep.exception.details.get("options"), ["local: x", "local:x"])

            # Ambiguous bare ref in named dict inputs reports exact slot & public container
            raw_named = deepcopy(raw_bare)
            raw_named["ops"][2]["inputs"] = {"data": "x"}
            raw_named["ops"][2]["depends_on"] = []
            with self.assertRaises(SchemaInvalid) as ctx_named:
                v624_operations.prepare_shorthand(None, "run_1", raw_named)
            self.assertEqual(ctx_named.exception.details.get("reason"), "ambiguous_local_subject_name")
            self.assertEqual(ctx_named.exception.details.get("field"), "ops[2].inputs.data")
            self.assertEqual(ctx_named.exception.details.get("public_field"), "ops[2].inputs")

            # Exact explicit local: references succeed in BOTH declaration orders and bind to the exact target
            for chosen in ("local: x", "local:x"):
                raw_explicit = deepcopy(raw_bare)
                raw_explicit["ops"][2]["inputs"] = [chosen]
                raw_explicit["ops"][2]["depends_on"] = [chosen]
                orig_explicit = deepcopy(raw_explicit)
                prepared = v624_operations.prepare_shorthand(None, "run_1", raw_explicit)
                self.assertEqual(raw_explicit, orig_explicit)
                self.assertEqual(prepared["ops"][2]["inputs"], [chosen])
                self.assertEqual(prepared["ops"][2]["depends_on"], [chosen])
                self.assertEqual(prepared["ops"][2]["parameters"], {"label": "x"})
                v6_graph.validate_body(prepared, lead_routes=True)
                aliases = v6_graph._aliases(prepared["ops"], "req_key_1")
                self.assertNotEqual(aliases["local: x"], aliases["local:x"])
                self.assertIn(chosen, aliases)

        # 2) WS-0 inconclusive hypothesis_relations preserve evidence_refs without casting support/oppose votes
        hconn = self.enterContext(closing(sqlite3.connect(":memory:")))
        hconn.row_factory = sqlite3.Row
        hconn.execute("CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, subject_id TEXT, payload_json TEXT)")
        hconn.execute("CREATE TABLE v6_decisions(run_id TEXT, decision_ref TEXT, request_json TEXT, receipt_json TEXT)")
        hconn.execute(
            "INSERT INTO v6_decisions VALUES(?, ?, ?, ?)",
            (
                "r_inc",
                "gxa_dec_2",
                json.dumps({
                    "decision": {
                        "mode": "amend",
                        "rationale": "inconclusive calibration",
                        "hypothesis_relations": [{
                            "hypothesis_ref": "hyp_1@1",
                            "relation": "inconclusive",
                            "evidence_refs": ["gxa_refA"],
                            "scope": "calibration check",
                        }],
                    }
                }),
                json.dumps({"outcome": "adopted", "event_id": 2}),
            ),
        )
        hconn.execute(
            "INSERT INTO v6_decisions VALUES(?, ?, ?, ?)",
            (
                "r_inc",
                "gxa_dec_3",
                json.dumps({
                    "decision": {
                        "mode": "amend",
                        "rationale": "supporting check",
                        "hypothesis_relations": [{
                            "hypothesis_ref": "hyp_1@1",
                            "relation": "supports",
                            "evidence_refs": ["gxa_refB"],
                            "scope": "follow-up check",
                        }],
                    }
                }),
                json.dumps({"outcome": "adopted", "event_id": 3}),
            ),
        )
        fake_proj = {
            "structured_hypotheses": [{
                "hypothesis_id": "hyp_1",
                "head_revision": 1,
                "document": {"status": "PROPOSED", "statement": "H1"},
            }],
            "pinned_revisions": [],
            "branches": [],
        }
        with patch.object(object_envelope, "project_hypotheses", return_value=fake_proj):
            # Before event 2: invisible
            p1 = object_envelope.project_hypotheses_for_export(
                hconn, "r_inc", as_of_seq=1,
                run_facts=object_envelope.RunFactPack("r_inc", 1, {}, {}, {}, {}),
            )
            self.assertEqual(p1[0]["directional_assessments"], [])
            self.assertEqual(p1[0]["derived_evidence_standing"], "no_linked_evidence")

            # At event 2: inconclusive is visible, preserves evidence_refs=["gxa_refA"], empty support/oppose
            p2 = object_envelope.project_hypotheses_for_export(
                hconn, "r_inc", as_of_seq=2,
                run_facts=object_envelope.RunFactPack("r_inc", 2, {}, {}, {}, {}),
            )
            self.assertEqual(p2[0]["derived_evidence_standing"], "undetermined")
            self.assertEqual(len(p2[0]["directional_assessments"]), 1)
            a2 = p2[0]["directional_assessments"][0]
            self.assertEqual(a2["source"], "lead_decision_relation")
            self.assertEqual(a2["direction"], "undetermined")
            self.assertEqual(a2["evidence_refs"], ["gxa_refA"])
            self.assertEqual(a2["supporting_refs"], [])
            self.assertEqual(a2["opposing_refs"], [])

            # At event 3: inconclusive does not conflict with supports; both preserve evidence_refs
            p3 = object_envelope.project_hypotheses_for_export(
                hconn, "r_inc", as_of_seq=3,
                run_facts=object_envelope.RunFactPack("r_inc", 3, {}, {}, {}, {}),
            )
            self.assertEqual(p3[0]["derived_evidence_standing"], "supported")
            self.assertEqual(len(p3[0]["directional_assessments"]), 2)
            self.assertEqual(p3[0]["directional_assessments"][0]["evidence_refs"], ["gxa_refA"])
            self.assertEqual(p3[0]["directional_assessments"][1]["evidence_refs"], ["gxa_refB"])
            self.assertEqual(p3[0]["directional_assessments"][1]["supporting_refs"], ["gxa_refB"])

        # 3) WS-3 explicit v6.verification.adverse must win over v6.node.settled cold-read fallback in BOTH orders
        ev_settled = {
            "event_id": 19,
            "event": "v6.node.settled",
            "node_id": "n1",
            "job_id": "j1",
            "branch_id": "b1",
            "status": "SUCCEEDED",
            "result_ref": "gxa_out",
        }
        ev_adverse = {
            "event_id": 17,
            "event": "v6.verification.adverse",
            "job_id": "j1",
            "node_id": "n1",
            "branch_id": "b1",
            "overall_verdict": "CONTRADICTED",
            "receipt_ref": "gxa_rec",
            "evidence_refs": ["gxa_out", "gxa_other"],
        }
        deltas_both_orders = []
        for changes_seq in ([ev_settled, ev_adverse], [ev_adverse, ev_settled]):
            snap_ord = {
                "scope": "run",
                "goal_version": 1,
                "evidence_refs": ["gxa_out", "gxa_other"],
                "branches": [{"branch_id": "b1", "status": "OPEN", "hypothesis": "H1"}],
                "nodes": [{
                    "node_id": "n1",
                    "job_id": "j1",
                    "branch_id": "b1",
                    "status": "SUCCEEDED",
                    "result_ref": "gxa_out",
                    "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
                }],
                "trigger": {"since_cursor": 10, "through_cursor": 20, "changes": changes_seq},
            }
            d_ord = v62_rounds.decision_delta(snap_ord, since_cursor=10)
            adv_items = [i for i in d_ord["changed_items"] if i["kind"] == "adverse_verification"]
            self.assertEqual(len(adv_items), 1)
            self.assertEqual(adv_items[0]["event_id"], 17)
            self.assertEqual(adv_items[0]["evidence_refs"], ["gxa_out", "gxa_other"])
            self.assertEqual(d_ord["generative_offers"][0]["evidence_refs"], ["gxa_out", "gxa_other"])
            deltas_both_orders.append((adv_items[0], d_ord["generative_offers"][0]))
        self.assertEqual(deltas_both_orders[0], deltas_both_orders[1])

        # Invisible explicit adverse event must not mask visible fallback
        snap_invis = {
            "scope": "run",
            "goal_version": 1,
            "evidence_refs": ["gxa_out"],
            "branches": [{"branch_id": "b1", "status": "OPEN", "hypothesis": "H1"}],
            "nodes": [{
                "node_id": "n1",
                "job_id": "j1",
                "branch_id": "b1",
                "status": "SUCCEEDED",
                "result_ref": "gxa_out",
                "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
            }],
            "trigger": {
                "since_cursor": 10,
                "through_cursor": 20,
                "changes": [ev_settled, {**ev_adverse, "evidence_refs": ["gxa_secret_unreleased"]}],
            },
        }
        d_invis = v62_rounds.decision_delta(snap_invis, since_cursor=10)
        adv_invis = [i for i in d_invis["changed_items"] if i["kind"] == "adverse_verification"]
        self.assertEqual(len(adv_invis), 1)
        self.assertEqual(adv_invis[0]["event_id"], 19)
        self.assertEqual(adv_invis[0]["evidence_refs"], ["gxa_out"])

        # 4) WS-3 malformed summary_json must be isolated at fixed cursors (including superseded path)
        vconn = self.enterContext(closing(sqlite3.connect(":memory:")))
        vconn.row_factory = sqlite3.Row
        consumption_gate.ensure_tables(vconn)
        vconn.execute(
            "CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, subject_id TEXT, new_state TEXT, payload_json TEXT)"
        )
        vconn.executemany(
            "INSERT INTO events VALUES(?, 'r_cur', ?, ?, ?, '{}')",
            [
                (1, "artifact.published", "gxa_r_bad", None),
                (2, "artifact.published", "gxa_r_leg", None),
                (3, "job.transition", "j_bad", "SUCCEEDED"),
                (4, "job.transition", "j_legacy", "SUCCEEDED"),
                (5, "artifact.published", "gxa_r_sup_old", None),
                (6, "job.transition", "j_sup", "SUCCEEDED"),
            ],
        )
        vconn.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_bad','r_cur','cap@1','gxa_r_bad','s1','VERIFIED',1,0,0,'op1','not-json','2026-01-01')"
        )
        vconn.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_nonobj','r_cur','cap@1','gxa_r_bad','s1b','VERIFIED',1,0,0,'op1','[]','2026-01-01')"
        )
        vconn.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_legacy','r_cur','cap@1','gxa_r_leg','s2','CONTRADICTED',1,2,0,'op1','{}','2026-01-01')"
        )
        # Superseded path: latest row corrupt + one corrupt superseded row + one valid superseded row at seq=3
        vconn.execute(
            "INSERT INTO p0_sci_verification_receipts VALUES('j_sup','r_cur','cap@1','gxa_r_sup_old','s3','CONTRADICTED',1,0,0,'op1','corrupt-latest','2026-01-02')"
        )
        cols = ", ".join(verification._RECEIPT_COLUMNS)
        vconn.execute(
            f"INSERT INTO p0_sci_verification_receipts_superseded({cols}) VALUES('j_sup','r_cur','cap@1','gxa_r_sup_old','s3a','VERIFIED',1,0,0,'op1',?,'2026-01-01')",
            (json.dumps({"settlement_event_id": 3}),),
        )
        vconn.execute(
            f"INSERT INTO p0_sci_verification_receipts_superseded({cols}) VALUES('j_sup','r_cur','cap@1','gxa_r_sup_old','s3b','CONTRADICTED',1,0,0,'op1','not-json-sup','2026-01-01')"
        )

        # Current state (cursor=None): j_bad -> UNASSESSED, j_legacy -> CONTRADICTED
        now_rec = evidence_audit_closeout._load_sci_receipts_by_job(vconn, "r_cur", through_event=None)
        self.assertEqual(now_rec["j_bad"]["overall_verdict"], "UNASSESSED")
        self.assertEqual(now_rec["j_legacy"]["overall_verdict"], "CONTRADICTED")

        # Fixed cursor=4: NO OperationalError, j_legacy preserved, j_bad/j_nonobj NOT backfilled
        st_4 = verification.project_run_verification_states(vconn, "r_cur", as_of_seq=4, check_retraction=False)
        self.assertIn("j_legacy", st_4)
        self.assertEqual(st_4["j_legacy"].overall_verdict, "CONTRADICTED")
        self.assertNotIn("j_bad", st_4)
        self.assertNotIn("j_nonobj", st_4)
        rec_4 = evidence_audit_closeout._load_sci_receipts_by_job(vconn, "r_cur", through_event=4)
        self.assertEqual(rec_4["j_legacy"]["overall_verdict"], "CONTRADICTED")
        self.assertNotIn("j_bad", rec_4)

        # Fixed cursor=6: j_sup recovers valid superseded row at seq=3 despite corrupt latest & corrupt superseded rows
        st_6 = verification.project_run_verification_states(vconn, "r_cur", as_of_seq=6, check_retraction=False)
        self.assertIn("j_sup", st_6)
        self.assertEqual(st_6["j_sup"].overall_verdict, "VERIFIED")
        self.assertEqual(st_6["j_sup"].settlement_event_id, 3)

        # 5) WS-3 same-thread multi-task ACK isolation in summarize_delta_telemetry
        tconn = self.enterContext(closing(sqlite3.connect(":memory:")))
        tconn.row_factory = sqlite3.Row
        tconn.execute("CREATE TABLE research_contexts(run_id TEXT, context_ref TEXT, snapshot_json TEXT, event_cursor INTEGER)")
        tconn.execute("CREATE TABLE v6_decision_tasks(run_id TEXT, context_ref TEXT, task_id TEXT)")
        tconn.execute("CREATE TABLE tasks(run_id TEXT, task_id TEXT, input_json TEXT)")
        tconn.execute("CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, actor TEXT, subject_id TEXT, payload_json TEXT)")
        tconn.execute("CREATE TABLE p0_root_deliveries(run_id TEXT, event_id TEXT, thread_id TEXT, text_sha256 TEXT, state TEXT, turn_id TEXT)")
        offer_dd = {
            "summary": {"has_actionable_delta": True},
            "generative_offers": [{"kind": "reassess_after_adverse_or_failure", "evidence_refs": ["gxa_1"]}],
        }
        brief_t = {"scope": "run", "snapshot_head_seq": 1, "decision_delta": offer_dd}
        brief_other = {"scope": "run", "snapshot_head_seq": 2, "decision_delta": {"summary": {}, "generative_offers": []}}
        tconn.execute("INSERT INTO research_contexts VALUES('r_ack','ctx_1',?,1)", (json.dumps({"snapshot_head_seq": 1, "decision_delta": offer_dd}),))
        tconn.execute("INSERT INTO v6_decision_tasks VALUES('r_ack','ctx_1','t')")
        tconn.execute("INSERT INTO tasks VALUES('r_ack','t',?)", (json.dumps({"brief": brief_t}),))
        tconn.execute("INSERT INTO tasks VALUES('r_ack','other',?)", (json.dumps({"brief": brief_other}),))
        sha_t = root_delivery._digest(v6_native.PREFIX + ids.canonical_json(brief_t))
        sha_o = root_delivery._digest(v6_native.PREFIX + ids.canonical_json(brief_other))
        tconn.execute("INSERT INTO p0_root_deliveries VALUES('r_ack','d1','th_1',?,'sent',NULL)", (sha_t,))
        tconn.execute("INSERT INTO p0_root_deliveries VALUES('r_ack','d2','th_1',?,'acknowledged','turn_2')", (sha_o,))
        tconn.executemany(
            "INSERT INTO events VALUES(?, 'r_ack', ?, 'th_1', ?, ?)",
            [
                (2, "gx.native_input.assigned", "d1", json.dumps({"task_id": "t"})),
                (3, "gx.native_input.assigned", "d2", json.dumps({"task_id": "other"})),
                (4, "v623.endpoints.received", "d2", json.dumps({"observed_stage": "TURN_ACKNOWLEDGED", "receipt": "d2"})),
            ],
        )
        for cur in (2, 3, 4, None):
            tel = v62_rounds.summarize_delta_telemetry(tconn, "r_ack", as_of_seq=cur)
            self.assertEqual(tel["offers_dispatched"], 1, f"cursor={cur}")
            self.assertEqual(tel["offers_acknowledged"], 0, f"cursor={cur} falsely attributed d2 ACK to t/d1")

        # Now explicit ACK of d1 at seq=5 marks t/d1 acknowledged ONLY from cursor=5 onward
        tconn.execute(
            "INSERT INTO events VALUES(5, 'r_ack', 'v623.endpoints.received', 'th_1', 'd1', ?)",
            (json.dumps({"observed_stage": "TURN_ACKNOWLEDGED", "receipt": "d1"}),),
        )
        self.assertEqual(v62_rounds.summarize_delta_telemetry(tconn, "r_ack", as_of_seq=4)["offers_acknowledged"], 0)
        self.assertEqual(v62_rounds.summarize_delta_telemetry(tconn, "r_ack", as_of_seq=5)["offers_acknowledged"], 1)

        # 6) Claude R01 non-blocking check: every Step 8B & claim_feedback reason token must be in _REASONS
        expected_reasons = {
            "missing_local_subject_name", "invalid_local_subject_name", "duplicate_local_subject_name",
            "ambiguous_local_subject_name", "ambiguous_local_label", "unknown_hypothesis_ref",
            "invalid_hypothesis_ref", "hypothesis_revision_not_visible", "hypothesis_revision_not_authorized",
            "evidence_ref_not_visible", "json_requires_artifact_reader", "source_not_registered",
            "unsupported_source_format", "proof_only_receipt", "artifact_not_authorized",
            "endpoint_not_authorized", "recipe_not_found", "unnamed_external_input",
            "ambiguous_recipe_producer", "unknown_tool_error",
            *claim_feedback._HINTS.keys(),
        }
        missing = sorted(expected_reasons - set(response_attribution._REASONS))
        self.assertEqual(missing, [], f"Unregistered reason tokens would silently fold to None: {missing}")
        for rtok in sorted(expected_reasons):
            diag = json.loads(response_attribution._diagnostic(
                {"path": "roots", "code": "SCHEMA_INVALID", "details": {"reason": rtok, "field": "ops[0].inputs[0]"}},
                "SCHEMA_INVALID",
                {"ops": []},
            ))
            self.assertEqual(diag["reason"], rtok)


if __name__ == "__main__":
    unittest.main()
