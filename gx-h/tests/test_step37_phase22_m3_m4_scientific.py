"""Phase 22 Commit 5 (P22-4) tests: real M3 cross-run material swap + answer flip,
real M4 in-run partial preservation across module pivot/guidance/hint/retraction,
and benchmark provenance / R03-locked metrics verification.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch, draft as make_draft
from gx_core.artifacts import ArtifactService
from gx_core.p0 import v6_jobs, v6_native
from gx_core.persistence import store


REPO_ROOT = Path(__file__).resolve().parents[2]
CIF_1VYM = REPO_ROOT / "examples/pcna/data/1VYM.cif"
CIF_9VGW = REPO_ROOT / "examples/pcna/data/9VGW.cif"
P22_BENCH = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step37_phase22_gate/run_phase22_paired_benchmark.py")


class Phase22M3M4ScientificTests(unittest.TestCase):
    def test_01_m3_cross_run_material_swap_method_reuse_fresh_evidence_and_answer_flip(self):
        """M3 mechanism test: Swap real wwPDB structures (1VYM -> 9VGW) across isolated Runs;
        verify BOTH a same-verdict recomputation control AND a genuine verdict flip under a
        pre-determined structural-biology question (apo PCNA homotrimer with annotated disulfide
        vs multi-entity PCNA-REV1 peptide complex without disulfide — zero post-hoc threshold tuning).
        """
        analysis_script = (
            "import json\n"
            "from pathlib import Path\n"
            "qc = json.loads(Path(INPUTS[0]['path']).read_text(encoding='utf-8'))\n"
            "obs = int(qc['observed_positions'])\n"
            "dec = int(qc['declared_positions'])\n"
            "cov = round(obs / dec, 4) if dec else 0.0\n"
            "n_chains = len(qc['chains'])\n"
            "n_disulf = int(qc.get('disulfide_records') or 0)\n"
            "# Same-verdict control (both 1VYM and 9VGW are multi-chain):\n"
            "single_chain_control = 'HIGH_COVERAGE_SINGLE_COPY' if (n_chains == 1 and cov >= 0.90) else 'MULTI_CHAIN_OR_LOWER_COVERAGE'\n"
            "# Pre-determined structural biology classification (apo PCNA trimer with disulfide vs multi-entity complex without):\n"
            "bio_verdict = 'APO_TRIMER_WITH_DISULFIDE' if (n_chains == 3 and n_disulf > 0) else 'COMPLEX_WITHOUT_DISULFIDE'\n"
            "Path(OUTPUT_PATH).write_text(json.dumps({\n"
            "    'entry': qc['entry'], 'chain_count': n_chains,\n"
            "    'disulfide_records': n_disulf,\n"
            "    'declared_positions': dec, 'observed_positions': obs,\n"
            "    'coverage_ratio': cov,\n"
            "    'same_verdict_control': single_chain_control,\n"
            "    'verdict': bio_verdict,\n"
            "}))\n"
        )

        def _run_material(work_dir: Path, cif_src: Path, tag: str) -> dict:
            work_dir.mkdir(parents=True, exist_ok=True)
            cif = work_dir / cif_src.name
            cif.write_bytes(cif_src.read_bytes())
            with ResearchStudy(
                work_dir / "study",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["deposited-polymer-record-qc@3"],
                    "input_files": [{"path": str(cif), "role": "structure"}],
                },
            ) as s:
                cif_ref = s.materials[0]
                br_op = {**make_branch(f"b_{tag}"), "budget_limits": {"job_submissions": 3, "cpu_seconds": 180}}
                dec = make_draft(
                    br_op,
                    {
                        "op": "add_node",
                        "branch": f"local:b_{tag}",
                        "node": f"local:n_{tag}",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": f"Measure polymer coverage on {cif_src.name}.",
                    },
                    evidence=(),
                )
                r = s.call(s.lead, v6_native.DECIDE, {"decision": dec}, f"dec-{tag}")
                nid = r["aliases"][f"local:n_{tag}"]
                node = s.settle(nid)
                self.assertEqual(node["status"], "SUCCEEDED")
                att = json.loads(s.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])

                # Bind next Lead turn, read fresh QC output, run identical reusable analysis transform!
                lead2 = s.next_actor("run")
                qc_doc = s.read_json_artifact(lead2, node["result_ref"], f"read-qc-{tag}")
                tf = s.call(
                    lead2,
                    "gx_python_transform",
                    {
                        "inputs": [node["result_ref"]],
                        "output_filename": f"coverage_verdict_{tag}.json",
                        "description": f"Compute structural coverage verdict for {cif_src.name}.",
                        "code": analysis_script,
                        "operation_key": f"tf-verdict-{tag}",
                    },
                    f"tf-verdict-{tag}",
                )
                verdict_doc = s.read_json_artifact(lead2, tf["artifact_ref"], f"read-verdict-{tag}")
                return {
                    "run_id": s.run_id,
                    "exec_key": node["exec_key"],
                    "executable": att["executable"],
                    "input_sha256": qc_doc["input_sha256"],
                    "entry": qc_doc["entry"],
                    "verdict": verdict_doc,
                }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1 = _run_material(root / "run_1vym", CIF_1VYM, "1vym")
            r2 = _run_material(root / "run_9vgw", CIF_9VGW, "9vgw")

            # Same deterministic method portable digest reused across runs!
            self.assertEqual(r1["executable"], r2["executable"])
            # Strictly distinct fresh evidence derived on swapped material (zero stale caching!)
            self.assertNotEqual(r1["run_id"], r2["run_id"])
            self.assertNotEqual(r1["exec_key"], r2["exec_key"])
            self.assertNotEqual(r1["input_sha256"], r2["input_sha256"])
            self.assertEqual(r1["entry"], "1VYM")
            self.assertEqual(r2["entry"], "9VGW")
            # 1) Same-verdict control: recomputed measurements differ cleanly while single-chain control stays equal
            self.assertNotEqual(r1["verdict"]["declared_positions"], r2["verdict"]["declared_positions"])
            self.assertNotEqual(r1["verdict"]["observed_positions"], r2["verdict"]["observed_positions"])
            self.assertNotEqual(r1["verdict"]["coverage_ratio"], r2["verdict"]["coverage_ratio"])
            self.assertEqual(r1["verdict"]["same_verdict_control"], "MULTI_CHAIN_OR_LOWER_COVERAGE")
            self.assertEqual(r2["verdict"]["same_verdict_control"], "MULTI_CHAIN_OR_LOWER_COVERAGE")

            # 2) Genuine pre-determined verdict flip: 1VYM (3 chains, 1 disulfide) vs 9VGW (6 chains, 0 disulfides)
            self.assertEqual(r1["verdict"]["chain_count"], 3)
            self.assertEqual(r1["verdict"]["disulfide_records"], 1)
            self.assertEqual(r1["verdict"]["verdict"], "APO_TRIMER_WITH_DISULFIDE")
            self.assertEqual(r2["verdict"]["chain_count"], 6)
            self.assertEqual(r2["verdict"]["disulfide_records"], 0)
            self.assertEqual(r2["verdict"]["verdict"], "COMPLEX_WITHOUT_DISULFIDE")
            self.assertNotEqual(r1["verdict"]["verdict"], r2["verdict"]["verdict"])

    def test_02_m4_in_run_partial_preservation_across_module_pivot_guidance_hint_and_retraction(self):
        """M4 orchestration mechanism test (deterministic; autonomous live pivot is audited separately):
        Module A outputs preserved while Module B receives guidance/peer hint & pivots -> Module C reuses A's work."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cif_a = root / "1VYM.cif"
            cif_b = root / "9VGW.cif"
            note = root / "counterevidence_note.json"
            cif_a.write_bytes(CIF_1VYM.read_bytes())
            cif_b.write_bytes(CIF_9VGW.read_bytes())
            note.write_text(json.dumps({
                "note": "Independent audit shows initial single-chain assumption on 9VGW is falsified; pivot required.",
                "disputed_claim": "9VGW_single_chain",
            }), encoding="utf-8")

            with ResearchStudy(
                root / "m4",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["deposited-polymer-record-qc@3"],
                    "input_files": [
                        {"path": str(cif_a), "role": "structure_a"},
                        {"path": str(cif_b), "role": "structure_b"},
                        {"path": str(note), "role": "audit_note"},
                    ],
                },
            ) as s:
                ref_a, ref_b, ref_note = s.materials[0], s.materials[1], s.materials[2]
                s.read_json_artifact(s.lead, ref_note, "lead-read-note")

                # 1) Lead opens Module A (on 1VYM) and Module B (on 9VGW + audit_note) concurrently in Round 1
                mod_a_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Quantify 1VYM deposited polymer coverage",
                        "expected_delivery": "1VYM QC artifact and coverage table",
                        "input_refs": [ref_a],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "sub_budget": {"api_calls": 10, "worker_tasks": 6, "job_submissions": 3, "cpu_seconds": 180},
                        "operation_key": "open-mod-a",
                    },
                    "open-mod-a",
                )
                mod_b_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Check 9VGW assumptions against audit_note",
                        "expected_delivery": "Counterevidence assessment or pivot proposal",
                        "input_refs": [ref_a, ref_b, ref_note],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "sub_budget": {"api_calls": 10, "worker_tasks": 6, "job_submissions": 3, "cpu_seconds": 180},
                        "operation_key": "open-mod-b",
                    },
                    "open-mod-b",
                )
                mid_a = mod_a_open["module_instance_id"]
                mid_b = mod_b_open["module_instance_id"]
                # Lead commits turn 1 watching evidence/guidance
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Monitor Module A and Module B progress.",
                            "evidence_refs": [ref_note],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "lead-turn-1",
                )

                # 2) Module A runs deposited-polymer-record-qc@3 on 1VYM, sends peer hint to Module B, and produces a valid derived summary!
                actor_a = s.next_actor(f"module:{mid_a}")
                actor_b = s.next_actor(f"module:{mid_b}")
                br_a = s.brief(actor_a)["module"]["branch_id"]
                dec_a = make_draft(
                    {
                        "op": "add_node",
                        "branch": br_a,
                        "node": "local:n_a_qc",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [ref_a],
                        "parameters": {},
                        "question": "Run polymer QC on 1VYM.",
                    },
                    evidence=(),
                )
                ra = s.call(actor_a, v6_native.DECIDE, {"decision": dec_a}, "mod-a-qc")
                nid_a = ra["aliases"]["local:n_a_qc"]
                node_a = s.settle(nid_a)
                self.assertEqual(node_a["status"], "SUCCEEDED")
                job_a_id = node_a["job_id"]

                # Bind Module A's continuation turn after Job A settles
                actor_a2 = s.next_actor(f"module:{mid_a}")
                # Cross-module peer hint via existing gx_send_research_hint on jointly readable original ref_a!
                hint_resp = s.call(
                    actor_a2,
                    "gx_send_research_hint",
                    {
                        "recipient_scope": f"module:{mid_b}",
                        "text": "1VYM polymer QC already completed cleanly on public input; verify 9VGW discrepancy.",
                        "source_refs": [ref_a],
                        "operation_key": "hint-a-to-b",
                    },
                    "hint-a-to-b",
                )
                self.assertTrue(hint_resp)
                qc_a = s.read_json_artifact(actor_a2, node_a["result_ref"], "a-read-qc")
                tf_a = s.call(
                    actor_a2,
                    "gx_python_transform",
                    {
                        "inputs": [node_a["result_ref"]],
                        "output_filename": "mod_a_valid_summary.json",
                        "description": "Valid preserved summary from Module A.",
                        "code": (
                            "import json; from pathlib import Path\n"
                            "d = json.loads(Path(INPUTS[0]['path']).read_text())\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps({'entry': d['entry'], 'observed': d['observed_positions']}))\n"
                        ),
                        "operation_key": "tf-mod-a-summary",
                    },
                    "tf-mod-a-summary",
                )
                out_a_ref = tf_a["artifact_ref"]
                rep_a = s.call(
                    actor_a2,
                    "gx_submit_module_report",
                    {
                        "status": "COMPLETE",
                        "findings": [{"text": f"1VYM verified with {qc_a['observed_positions']} observed positions.", "source_refs": [out_a_ref]}],
                        "gaps": ["Cross-check 1VYM against pivoted 9VGW analysis."],
                        "artifact_refs": [out_a_ref],
                        "next_steps": ["Reuse 1VYM QC in synthesis."],
                        "operation_key": "rep-mod-a",
                    },
                    "rep-mod-a",
                )

                # 3) Module B reads counterevidence note, sees peer hint, asks Lead for in-flight guidance via gx_request_guidance!
                s.read_json_artifact(actor_b, ref_note, "b-read-note")
                b_ctx = s.call(actor_b, "gx_task_context", {"full": True}, "b-ctx-hint")
                self.assertTrue(any("1VYM polymer QC" in str(h.get("text", "")) for h in (b_ctx.get("peer_hints") or [])))
                g_req = s.call(
                    actor_b,
                    "gx_request_guidance",
                    {
                        "reason": "Counterevidence note falsifies initial 9VGW assumption; should we submit counterevidence and pivot to Module C?",
                        "options": ["Submit counterevidence report and pivot to Module C"],
                        "artifact_refs": [ref_note],
                        "operation_key": "b-ask-guidance",
                    },
                    "b-ask-guidance",
                )
                self.assertTrue(g_req)
                s.advance()

                # 4) Lead receives Module A's intact report (artifact_refs + attributed gap) AND Module B's guidance request -> replies via gx_reply_module!
                lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
                idx_a = next(e for e in brief2["module_report_index"] if e["report_ref"] == rep_a["report_ref"])
                self.assertIn(out_a_ref, idx_a["artifact_refs"])
                self.assertEqual(idx_a["gaps_count"], 1)
                reply_resp = s.call(
                    lead2,
                    "gx_reply_module",
                    {
                        "module_instance_id": mid_b,
                        "message": "Record the counterevidence and close Module B so Module C can pivot without rerunning Module A's valid 1VYM QC.",
                        "operation_key": "lead-reply-b",
                    },
                    "lead-reply-b",
                )
                self.assertTrue(reply_resp)
                s.call(
                    lead2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Await Module B counterevidence report before opening Module C.",
                            "evidence_refs": [rep_a["report_ref"], out_a_ref],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "lead-turn-2",
                )

                # 5) Simulate App Server completing Module B's paused guidance turn, then resume on SAME thread!
                from acceptance.v62a.interleavings_fixture import Actor
                from unittest.mock import patch as _patch
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT OR REPLACE INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,total_tokens) VALUES(?,?,'completed',10)",
                        (actor_b.thread, actor_b.turn),
                    )
                    s.conn.execute(
                        "UPDATE budget_reservations SET status='SETTLED' WHERE reservation_ref IN ("
                        "SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=? AND reservation_ref IS NOT NULL)",
                        (actor_b.thread,),
                    )
                s.roots.active_turns.pop(actor_b.thread, None)
                b2_tid_row = s.conn.execute(
                    "SELECT d.task_id FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
                    "WHERE d.run_id=? AND d.scope=? AND t.status IN ('READY','CLAIMED','RUNNING') ORDER BY d.rowid DESC LIMIT 1",
                    (s.run_id, f"module:{mid_b}"),
                ).fetchone()
                b2_row = s.roots._claim(b2_tid_row["task_id"])
                b2_thread = b2_row["thread_id"]
                b2_turn = "turn-" + b2_row["lease_id"]
                b2_text = s.delivery_text(b2_row)
                b2_ev_id = s.roots._first_turn_delivery_id(b2_row) or ("start:" + b2_row["root_key"])
                def _b2_respond(method, params):
                    if method == "thread/read":
                        return {"thread": {"id": b2_thread, "status": {"type": "idle"}}}
                    return {"turn": {"id": b2_turn}}
                with _patch.object(s.roots, "_request", _b2_respond):
                    s.roots.delivery.deliver(b2_thread, b2_text, event_id=b2_ev_id)
                s.roots.active_turns[b2_thread] = b2_turn
                actor_b2 = Actor(b2_tid_row["task_id"], b2_row["lease_id"], f"module:{mid_b}", b2_thread, b2_turn)
                self.assertEqual(actor_b2.thread, actor_b.thread, "Guidance reply must resume Module B on same thread")
                rep_b = s.call(
                    actor_b2,
                    "gx_submit_module_report",
                    {
                        "status": "COMPLETE",
                        "findings": [{
                            "kind": "counterevidence",
                            "text": "Audit note refutes single-chain assumption on 9VGW; original route withdrawn.",
                            "source_refs": [ref_note],
                        }],
                        "gaps": ["Run fresh pivoted verification on 9VGW in Module C."],
                        "artifact_refs": [ref_note],
                        "next_steps": ["Open pivoted Module C."],
                        "operation_key": "rep-mod-b-ce",
                    },
                    "rep-mod-b-ce",
                )
                s.advance()

                # 6) Lead opens Round 2 Module C citing Module A's preserved output AND shared public 1VYM + 9VGW!
                lead3 = s.next_actor("run")
                brief3 = s.brief(lead3)
                # Both Module A's preserved artifact AND Module B's counterevidence are present!
                self.assertIn(out_a_ref, brief3["evidence_refs"])
                self.assertTrue(any(r["report_ref"] == rep_b["report_ref"] and r.get("counterevidence") for r in brief3["module_report_index"]))
                mod_c_open = s.call(
                    lead3,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 2,
                        "focus": "Synthesize preserved 1VYM QC with fresh pivoted 9VGW QC",
                        "expected_delivery": "Joint comparison reusing 1VYM QC without recomputing it",
                        "input_refs": [ref_a, ref_b, out_a_ref],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "sub_budget": {"api_calls": 10, "worker_tasks": 6, "job_submissions": 3, "cpu_seconds": 180},
                        "operation_key": "open-mod-c",
                    },
                    "open-mod-c",
                )
                mid_c = mod_c_open["module_instance_id"]
                actor_c = s.next_actor(f"module:{mid_c}")
                # Module C can read Module A's preserved derived summary directly!
                preserved_a = s.read_json_artifact(actor_c, out_a_ref, "c-read-a-summary")
                self.assertEqual(preserved_a["entry"], "1VYM")
                # Module C dispatches BOTH 1VYM (REUSED from Module A's physical job — zero recomputation!) AND 9VGW (fresh SUCCEEDED!)
                br_c = s.brief(actor_c)["module"]["branch_id"]
                dec_c = make_draft(
                    {
                        "op": "add_node",
                        "branch": br_c,
                        "node": "local:n_c_1vym",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [ref_a],
                        "parameters": {},
                        "question": "Reuse Module A's valid 1VYM QC.",
                    },
                    {
                        "op": "add_node",
                        "branch": br_c,
                        "node": "local:n_c_9vgw",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [ref_b],
                        "parameters": {},
                        "question": "Fresh pivoted QC on 9VGW.",
                    },
                    evidence=(out_a_ref,),
                )
                rc = s.call(actor_c, v6_native.DECIDE, {"decision": dec_c}, "mod-c-both")
                row_c_1vym = s.settle(rc["aliases"]["local:n_c_1vym"])
                row_c_9vgw = s.settle(rc["aliases"]["local:n_c_9vgw"])
                # Module A's valid 1VYM physical job was PRESERVED AND REUSED (zero duplicate execution)!
                self.assertEqual(row_c_1vym["status"], "REUSED")
                self.assertEqual(row_c_1vym["job_id"], job_a_id)
                # Pivoted 9VGW job ran FRESH!
                self.assertEqual(row_c_9vgw["status"], "SUCCEEDED")
                self.assertNotEqual(row_c_9vgw["job_id"], job_a_id)

    def test_03_benchmark_provenance_preserves_recorded_git_head_and_reports_r03_metrics(self):
        """Provenance helper preserves recorded git_head (never stamping current HEAD) and emits all R03-locked metrics."""
        if not P22_BENCH.is_file():
            self.skipTest("Phase 22 benchmark script not present outside repo")
        spec = importlib.util.spec_from_file_location("p22_bench", str(P22_BENCH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "reused_arm"
            rdir.mkdir()
            # 1) Missing stderr log & no prior -> MUST return UNKNOWN (never current HEAD!)
            h_unknown, src_unknown = mod.resolve_recorded_git_head(rdir, None)
            self.assertEqual(h_unknown, "UNKNOWN")
            self.assertEqual(src_unknown, "UNKNOWN")

            # 2) Present run.stderr.log with OLD recorded HEAD -> MUST return OLD recorded HEAD!
            old_sha = "1111111122222222333333334444444455555555"
            (rdir / "run.stderr.log").write_text(f"=== LAUNCH ===\nHEAD={old_sha}\n", encoding="utf-8")
            h_rec, src_rec = mod.resolve_recorded_git_head(rdir, None)
            self.assertEqual(h_rec, old_sha)
            self.assertEqual(src_rec, "run.stderr.log")

            # 3) Exact judge isolation wording & locked metric keys on a real host R3 DB (if present)
            self.assertEqual(mod.JUDGE_ISOLATION_LABEL, "FRESH_CONTEXT_SAME_HOST")
            r3_db = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step36_phase21_gate/runs_m2_paired_live_r3/s2_conf_cand/state/gx.db")
            if r3_db.is_file():
                m = mod.extract_db_metrics(r3_db)
                for req_key in (
                    "judge_isolation", "transport_per_closed_goal", "claims_bytes",
                    "always_full_5keys_delta_bytes", "unverified_exposure_count",
                    "context_repeated_bytes", "first_call_brief_overlap_bytes",
                    "first_call_transmitted_bytes", "followup_read_bytes",
                    "token_confidence_breakdown", "duplicate_job_ledger", "resume_ledger",
                ):
                    self.assertIn(req_key, m, f"Missing R03-locked metric key: {req_key}")
                self.assertEqual(m["unverified_exposure_count"], 0)
                self.assertEqual(m["judge_isolation"], "FRESH_CONTEXT_SAME_HOST")


if __name__ == "__main__":
    unittest.main()
