"""End-to-end tests for GX v3 Codex-Native Autonomous Research Runtime (built on sealed Stage 0)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[2]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))
if str(HARNESS_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT.parent))

from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v2.verifier import VerifierRegistry
from gx_core.v3.agent_loop import ResearchAgentLoop
from gx_core.v3.catalog import UnifiedCatalog
from gx_core.v3.evidence import fold, scan_all_events
from gx_core.v3.session import ResearchSession, resident_tool_schemas


class TestGXv3CodexNativeAutonomy(unittest.TestCase):
    def test_01_codex_native_script_autonomy_zero_ceremony_and_0700_workspace(self) -> None:
        """Brain works in 0700 private dir, writes plain .py, auto-seals work/out/, runs via gx_run, publishes exploratory."""
        with tempfile.TemporaryDirectory(prefix="gx_v3_t1_") as td:
            os.chmod(td, 0o700)  # Strict 0700 private dir MUST work cleanly (lazy BlindSandbox!)
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 100, "cpu_seconds": 3600})
            eng = ComputeEngine(store, arts, bud, root / "jobs")
            run = store.create_run("proj-v3-t1")
            sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
            try:
                # Tool schema stays compact <= 6144 B with 7 tools
                schemas = sess.tool_schemas()
                self.assertEqual(len(schemas), 7)
                self.assertLessEqual(len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 6144)

                # 1. Brain uses gx_exec to write input data into work/out/ -> auto-sealed with immediate ref!
                ex1 = sess.dispatch("gx_exec", {"command": "printf '[1, 2, 3]' > out/nums.json"})
                self.assertEqual(ex1["returncode"], 0)
                self.assertEqual(len(ex1["sealed_outputs"]), 1)
                nums_ref = ex1["sealed_outputs"][0]["ref"]

                # 2. Brain writes a PLAIN Python script (ZERO GX_METHOD_SPEC ceremony!) and runs it via gx_run!
                plain_code = (
                    "import json, sys\nfrom pathlib import Path\n"
                    "data = json.loads(Path(sys.argv[sys.argv.index('--data')+1]).read_text())\n"
                    "out = Path(sys.argv[sys.argv.index('--out')+1])\n"
                    "(out / 'mean.json').write_text(json.dumps({'mean': sum(data)/len(data)}))\n"
                )
                (root / "work" / "calc_mean.py").write_text(plain_code, encoding="utf-8")
                found = sess.dispatch("gx_find", {"query": "calc_mean"})
                self.assertTrue(any(it["id"] == "calc_mean.py" for it in found["items"]))

                r_plain = sess.dispatch("gx_run", {"method": "./calc_mean.py", "inputs": [{"role": "data", "ref": nums_ref}]})
                self.assertEqual(r_plain["status"], "SUCCEEDED")
                mean_ref = r_plain["outputs"]["mean.json"]

                # 3. Direct content preview via gx_find(ref=...)!
                preview = sess.dispatch("gx_find", {"ref": mean_ref})
                self.assertEqual(preview["preview"], {"mean": 2.0})

                # 4. Brain records observation and publishes exploratory finding -> SEALS CLEANLY (NOT blocked by NOT_REQUIRED!)
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Mean of [1,2,3] is 2.0", "hypothesis_id": "h_mean", "relation": "propose",
                    "observation": {
                        "observation_id": "obs_mean_1", "supports": ["h_mean"],
                        "job_id": r_plain["job_id"], "output_ref": mean_ref, "output_name": "mean.json",
                        "metric": "mean", "value": 2.0,
                    },
                })
                pub_exp = sess.dispatch("gx_publish", {"report": "Computed mean = 2.0 from [1,2,3].", "refs": [mean_ref], "verdict": "SUPPORTED", "claims": ["h_mean"]})
                self.assertTrue(pub_exp["sealed"], pub_exp)
                self.assertEqual(pub_exp["verification_tier"], "EXPLORATORY_REPRODUCIBLE")
                self.assertEqual(pub_exp["endorsed_hypotheses"], ["h_mean"])

                # 5. Cannot falsely claim INDEPENDENTLY_VERIFIED without a real independent verifier!
                pub_fake_ver = sess.dispatch("gx_publish", {
                    "report": "Claiming independent verification!", "refs": [mean_ref],
                    "verdict": "SUPPORTED", "claims": ["h_mean"], "require_verified": True,
                })
                self.assertFalse(pub_fake_ver["sealed"])
            finally:
                sess.close()
                store.close()

    def test_02_224_installed_tools_0_leftovers_and_real_meter_verifier_with_piggyback_guard(self) -> None:
        """All 224 installed tools discoverable & render with 0 leftover placeholders; real meter pipeline runs via gx_run."""
        with tempfile.TemporaryDirectory(prefix="gx_v3_t2_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 500, "cpu_seconds": 3600})
            vreg = VerifierRegistry()
            eng = ComputeEngine(store, arts, bud, root / "jobs", verifier_registry=vreg)
            run = store.create_run("proj-v3-t2")
            sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=True)
            try:
                # 1. Verify ALL 224 installed capabilities resolve with 0 leftover placeholders!
                sess.catalog._ensure_installed()
                self.assertEqual(sum(1 for m in sess.catalog._methods.values() if m.source_mode == "installed"), 224)
                self.assertGreaterEqual(len(sess.catalog._methods), 224)
                dummy = arts.seal(run["run_id"], b"{}", media_type="application/json")
                ph_re = re.compile(r"\{(data|weights|harness|workspace|env\.prefix|env\.bin\.[^}]+|data\.\d+|weights\.\d+)\}")
                for mid, spec in sorted(sess.catalog._methods.items()):
                    edges = [{"role": r, "ref": dummy.ref} for r in spec.input_roles if r not in spec.optional_roles]
                    params = dict(spec.parameter_defaults)
                    for tok in spec.argv_template:
                        for pm in re.findall(r"\{param\.([A-Za-z0-9_-]+)\}", tok):
                            params.setdefault(pm, "x")
                    bc = spec.to_bound_call(run_id=run["run_id"], op_id=f"chk_{mid}", edges=edges, params=params, ops=None, artifacts=arts, store=store, budget_ref="b1")
                    staged = [{"role": e.role, "seq": e.seq, "staged_path": f"/s/{e.role}"} for e in bc.inputs]
                    rendered = eng._render_argv({"argv_template": bc.argv_template, "params": bc.params, "env_python": bc.env_python, "entry_script": bc.entry_script}, staged, root / "o")
                    self.assertFalse([t for t in rendered if ph_re.search(t)], f"{mid} had leftover placeholders: {rendered}")

                # 2. Run REAL installed meter-telemetry-ingest@3 -> meter-energy-balance@3 directly via gx_run!
                window = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}
                raw_ref = arts.seal(run["run_id"], json.dumps({
                    "site_id": "site-v3", "unit": "kWh", "window": window, "cadence_minutes": 30,
                    "expected_channels": ["ch_a", "ch_b"], "reported_loss_kwh": 0.0,
                    "intervals": [
                        {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
                        {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
                    ],
                }).encode("utf-8"), media_type="application/json")
                spec_tol1 = arts.seal(run["run_id"], json.dumps({"site_id": "site-v3", "unit": "kWh", "window": window, "tolerance_kwh": 1.0, "expected_channels": ["ch_a", "ch_b"]}).encode("utf-8"), media_type="application/json")
                spec_tol5 = arts.seal(run["run_id"], json.dumps({"site_id": "site-v3", "unit": "kWh", "window": window, "tolerance_kwh": 5.0, "expected_channels": ["ch_a", "ch_b"]}).encode("utf-8"), media_type="application/json")

                r_in = sess.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw_ref.ref}]})
                self.assertEqual(r_in["status"], "SUCCEEDED")
                ts_ref = r_in["outputs"]["telemetry_series.json"]

                r_b1 = sess.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": ts_ref}, {"role": "meter_spec", "ref": spec_tol1.ref}]})
                self.assertEqual(r_b1["scientific_verdict"], "CONTRADICTED")
                bal1_ref = r_b1["outputs"]["balance.json"]
                # Citing CONTRADICTED balance.json for SUPPORTED is blocked; REFUTED seals cleanly!
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Conserved under 1 kWh!", "refs": [bal1_ref], "verdict": "SUPPORTED"})["sealed"])
                self.assertTrue(sess.dispatch("gx_publish", {"report": "Refuted: residual is -4 kWh vs 1 kWh.", "refs": [bal1_ref], "verdict": "REFUTED"})["sealed"])

                r_b5 = sess.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": ts_ref}, {"role": "meter_spec", "ref": spec_tol5.ref}]})
                self.assertEqual(r_b5["scientific_verdict"], "VERIFIED")
                bal5_ref = r_b5["outputs"]["balance.json"]
                pub_v = sess.dispatch("gx_publish", {"report": "Conserved within 5 kWh.", "refs": [bal5_ref], "verdict": "SUPPORTED", "require_verified": True})
                self.assertTrue(pub_v["sealed"], pub_v)
                self.assertEqual(pub_v["verification_tier"], "INDEPENDENTLY_VERIFIED")

                # 3. Piggyback unverified side-output on a VERIFIED job MUST stay UNASSESSED (not inherit VERIFIED!)
                side_ref = arts.seal(run["run_id"], b'{"estimate": 999}', media_type="application/json").ref
                sess.record_observation({
                    "observation_id": "obs_piggyback", "issue": "piggy", "supports": ["H_piggy"],
                    "job_id": r_b5["job_id"], "output_ref": side_ref, "output_name": "estimate.json",
                })
                pub_piggy = sess.dispatch("gx_publish", {"report": "Claiming H_piggy from unverified side file!", "verdict": "SUPPORTED", "claims": ["H_piggy"]}, issue="piggy")
                self.assertFalse(pub_piggy["sealed"], "Unverified side output on a VERIFIED job must NOT inherit VERIFIED!")
                self.assertIn("obs_piggyback", pub_piggy["unassessed_observations"])
            finally:
                sess.close()
                store.close()

    def test_03_three_codex_scientific_traps_eliminated_and_r15_cross_run_freshness(self) -> None:
        """Eliminates P0-1 (empty SUPPORTED), P0-2 (discriminating obs A vs B), P0-3 (stale cross-run R15 op_id)."""
        with tempfile.TemporaryDirectory(prefix="gx_v3_t3_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 100, "cpu_seconds": 3600})
            eng = ComputeEngine(store, arts, bud, root / "jobs")
            run_a = store.create_run("run-A")
            run_b = store.create_run("run-B")
            sess_a = ResearchSession(store, arts, bud, eng, run_id=run_a["run_id"], work_dir=root / "wa", budget_ref="b1", load_installed_catalog=False)
            sess_b = ResearchSession(store, arts, bud, eng, run_id=run_b["run_id"], work_dir=root / "wb", budget_ref="b1", load_installed_catalog=False)
            try:
                # 1. P0-1: Empty session NEVER defaults to SUPPORTED; explicit SUPPORTED with 0 evidence is BLOCKED!
                p_empty = sess_a.dispatch("gx_publish", {"report": "Evidence insufficient so far."}, issue="empty-iss")
                self.assertTrue(p_empty["sealed"])
                self.assertEqual(p_empty["claim_verdict"], "INCONCLUSIVE")
                p_fake = sess_a.dispatch("gx_publish", {"report": "H1 is fully proved!", "verdict": "SUPPORTED"}, issue="empty-iss")
                self.assertFalse(p_fake["sealed"])
                self.assertEqual(p_fake["blockers"][0]["code"], "no_valid_supporting_evidence")

                # 2. P0-2: Discriminating observation (supports A AND refutes B) CLEANLY supports A with ZERO prose regexes!
                sess_a.dispatch("gx_send", {"to": "board", "text": "Hypothesis A", "hypothesis_id": "hyp_A", "relation": "propose"}, issue="disc")
                sess_a.dispatch("gx_send", {"to": "board", "text": "Hypothesis B", "hypothesis_id": "hyp_B", "relation": "propose"}, issue="disc")
                sess_a.dispatch("gx_send", {
                    "to": "board", "text": "Discriminating measurement favors A over B",
                    "observation": {"observation_id": "obs_disc_1", "supports": ["hyp_A"], "refutes": ["hyp_B"], "metric": "ddg", "value": -3.2},
                }, issue="disc")
                # Notice report does NOT need to spell 'obs_disc_1' or 'hyp_B' — system auto-renders evidence table!
                p_disc = sess_a.dispatch("gx_publish", {"report": "Data strongly favors A.", "verdict": "SUPPORTED", "claims": ["hyp_A"]}, issue="disc")
                self.assertTrue(p_disc["sealed"], p_disc)
                self.assertEqual(p_disc["endorsed_hypotheses"], ["hyp_A"])
                self.assertEqual(p_disc["evidence_table"]["refuting_by_hypothesis"], {"hyp_B": ["obs_disc_1"]})
                self.assertIn("obs_disc_1", p_disc["rendered_report"])

                # 3. P0-3: Cross-run R15 freshness (retract in Run B -> SAME report text in Run A MUST BLOCK, not replay stale SEALED!)
                same_bytes = b'{"batch":"identical","v":42}'
                ref_b1 = arts.seal(run_b["run_id"], same_bytes, object_type="gx.mat/1")
                ref_b2 = arts.seal(run_b["run_id"], same_bytes, object_type="gx.mat/1")
                sess_b.record_source("mat_recalled", ref_b1.ref)
                sess_b.record_source("mat_independent", ref_b2.ref)
                sess_a.record_observation({
                    "observation_id": "obs_from_b1", "issue": "r15-fresh", "supports": ["h_b1"],
                    "source_edges": [{"origin_run": run_b["run_id"], "source_id": "mat_recalled", "ref": ref_b1.ref}],
                })
                sess_a.record_observation({
                    "observation_id": "obs_from_b2", "issue": "r15-fresh", "supports": ["h_b2"],
                    "source_edges": [{"origin_run": run_b["run_id"], "source_id": "mat_independent", "ref": ref_b2.ref}],
                })
                # Publish BEFORE recall -> succeeds
                ok_before = sess_a.dispatch("gx_publish", {"report": "h_b1 holds", "verdict": "SUPPORTED", "claims": ["h_b1"]}, issue="r15-fresh")
                self.assertTrue(ok_before["sealed"])
                # Retract mat_recalled in Run B -> re-publishing EXACT SAME report text in Run A MUST BLOCK!
                sess_b.retract_source("mat_recalled", ref=ref_b1.ref, reason="contaminated")
                blk_after = sess_a.dispatch("gx_publish", {"report": "h_b1 holds", "verdict": "SUPPORTED", "claims": ["h_b1"]}, issue="r15-fresh")
                self.assertFalse(blk_after["sealed"], "Cross-run retraction MUST invalidate stale publish idempotency key!")
                # Independent ref_b2 (IDENTICAL SHA!) STILL seals cleanly!
                ok_b2 = sess_a.dispatch("gx_publish", {"report": "h_b2 holds independently", "verdict": "SUPPORTED", "claims": ["h_b2"]}, issue="r15-fresh")
                self.assertTrue(ok_b2["sealed"], ok_b2)
                self.assertEqual(ok_b2["endorsed_hypotheses"], ["h_b2"])
            finally:
                sess_a.close()
                sess_b.close()
                store.close()

    def test_04_real_agent_loop_subagents_blind_isolation_pi_steering_and_crash_resume(self) -> None:
        """Full autonomous brain loop with ZERO manual host wiring after prompt: script, subagent, blind seat, steering, resume."""
        with tempfile.TemporaryDirectory(prefix="gx_v3_t4_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 100, "cpu_seconds": 3600})
            eng = ComputeEngine(store, arts, bud, root / "jobs")
            run = store.create_run("proj-v3-loop")
            sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
            (root / "work" / "secret_lead_note.txt").write_text("TOP_SECRET_LEAD_BIAS", encoding="utf-8")

            step_counter = {"lead": 0, "blind": 0, "helper": 0}
            blind_checks = {"cannot_read_secret": False, "read_bundle": False}

            def mock_brain(messages, tools, *, seat_id="lead"):
                if seat_id == "lead":
                    step_counter["lead"] += 1
                    n = step_counter["lead"]
                    if n == 1:
                        # Turn 1: write analysis script + data in work/ and run it!
                        return {
                            "content": "Writing dataset and analysis script.",
                            "tool_calls": [
                                {"id": "c1", "name": "gx_exec", "arguments": {
                                    "command": (
                                        "printf '{\"a\": 10, \"b\": 2}' > out/exp.json && "
                                        "cat > score.py <<'PY'\n"
                                        "import json, sys\nfrom pathlib import Path\n"
                                        "d = json.loads(Path(sys.argv[sys.argv.index('--exp')+1]).read_text())\n"
                                        "out = Path(sys.argv[sys.argv.index('--out')+1])\n"
                                        "(out / 'diff.json').write_text(json.dumps({'diff': d['a'] - d['b']}))\n"
                                        "PY"
                                    )
                                }}
                            ],
                        }
                    if n == 2:
                        prev = json.loads(messages[-1]["content"])
                        exp_ref = prev["sealed_outputs"][0]["ref"]
                        return {
                            "content": "Running ./score.py and delegating blind reviewer + normal helper.",
                            "tool_calls": [
                                {"id": "c2", "name": "gx_run", "arguments": {"method": "./score.py", "inputs": [{"role": "exp", "ref": exp_ref}]}},
                                {"id": "c3", "name": "gx_delegate", "arguments": {"question": "Blind-check item_001.dat", "kind": "subagent", "refs": [exp_ref], "blind": True}},
                            ],
                        }
                    if n == 3:
                        # Check PI steering arrived or record observation & stop before simulated crash!
                        return {"content": "Intermediate checkpoint complete.", "tool_calls": []}
                    if n == 4:
                        # Resumed after simulated crash + PI steering! Verify steering message is in messages!
                        joined = "\n".join(str(m.get("content", "")) for m in messages)
                        assert "PI_STEER_CHECK" in joined, f"Missing PI steering in resumed history: {joined}"
                        return {
                            "content": "Publishing final conclusion after crash resume & PI steering.",
                            "tool_calls": [
                                {"id": "c4", "name": "gx_send", "arguments": {
                                    "to": "board", "text": "Confirmed diff=8",
                                    "observation": {"observation_id": "obs_diff8", "supports": ["H_diff"], "metric": "diff", "value": 8},
                                }},
                                {"id": "c5", "name": "gx_publish", "arguments": {
                                    "report": "Autonomous research verified diff=8 after blind audit and PI steering.",
                                    "verdict": "SUPPORTED", "claims": ["H_diff"], "final": True,
                                }},
                            ],
                        }
                    return {"content": "Done.", "tool_calls": []}

                # Child blind seat!
                step_counter["blind"] += 1
                if step_counter["blind"] == 1:
                    # Try reading secret_lead_note.txt (MUST fail!) AND read $GX_BLIND_BUNDLE/item_001.dat (MUST succeed!)
                    return {
                        "content": "Inspecting blind bundle.",
                        "tool_calls": [{
                            "id": "b1", "name": "gx_exec",
                            "arguments": {"command": f"cat {root / 'work' / 'secret_lead_note.txt'} 2>&1 || true; echo '---'; cat $GX_BLIND_BUNDLE/item_001.dat > $GX_BLIND_OUT/review.json; cat $GX_BLIND_OUT/review.json"},
                        }],
                    }
                if step_counter["blind"] == 2:
                    res_txt = json.loads(messages[-1]["content"])["stdout"]
                    blind_checks["cannot_read_secret"] = "TOP_SECRET_LEAD_BIAS" not in res_txt
                    blind_checks["read_bundle"] = '"a": 10' in res_txt
                    return {
                        "content": "Submitting blind review.",
                        "tool_calls": [{"id": "b2", "name": "gx_send", "arguments": {"to": "lead", "text": "Blind check verified a=10, b=2."}}],
                    }
                return {"content": "Blind review finished.", "tool_calls": []}

            loop1 = ResearchAgentLoop(sess, mock_brain, issue="auto-e2e")
            out1 = loop1.run("Test hypothesis H_diff autonomously.")
            self.assertEqual(out1["run_status"], "ACTIVE")
            self.assertTrue(blind_checks["cannot_read_secret"], "Blind seat MUST NOT read lead workspace secret!")
            self.assertTrue(blind_checks["read_bundle"], "Blind seat MUST read de-identified bundle!")
            # Verify lead ACTUALLY received the blind child's submission text & attachment ref (Seat 1 P0-2!)
            lead_msgs = [
                ev["payload"]["message"] for ev in scan_all_events(store, run["run_id"])
                if ev["kind"] == "agent.message" and ev["payload"].get("seat_id") == "lead"
            ]
            lead_joined = "\n".join(str(m.get("content", "")) for m in lead_msgs)
            self.assertIn("Blind check verified a=10, b=2.", lead_joined)
            self.assertIn("review.json", lead_joined)

            # Simulate crash + PI steering + full restart on SAME SQLite DB!
            loop1.send_pi_message("PI_STEER_CHECK: please publish final summary now.")
            sess.close()
            store.close()

            store2 = open_store(root / "proj.db")
            arts2 = ArtifactStore(store2, root / "objects")
            bud2 = BudgetLedger(store2)
            eng2 = ComputeEngine(store2, arts2, bud2, root / "jobs")
            sess2 = ResearchSession(store2, arts2, bud2, eng2, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
            try:
                loop2 = ResearchAgentLoop(sess2, mock_brain, issue="auto-e2e")
                out2 = loop2.run("Test hypothesis H_diff autonomously.")
                self.assertEqual(out2["run_status"], "COMPLETED")
                self.assertEqual(len(out2["board"]["sealed_milestones"]), 1)
                self.assertEqual(out2["board"]["sealed_milestones"][0]["endorsed_hypotheses"], ["H_diff"])
            finally:
                sess2.close()
                store2.close()

    def test_05_direct_bio_libraries_zero_ipc_elisa_model_divergence_and_cli(self) -> None:
        """Bio truth libraries run directly in Python (<1ms, zero IPC!), preserve AF3 vs AF2 divergence, CLI works."""
        # Run bio truth & ELISA model-divergence check in clean isolated worker (host stays 0 bio imports!)
        code = r"""
import json, sys, tempfile, time
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2], sys.argv[3]]
import assay_pack
from evaluation import deduplicate_prediction_bundle, build_evaluation_table

with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    # Two divergent models (AF3=0.9 vs ColabFold=0.1, both interface_check=FAIL!)
    pred_doc = {
        "schema": "gx.bio.evaluation_table/1", "raw_ref": "b1",
        "rows": [
            {"row_id": "r1", "bundle_ref": "b1", "member_id": "m1", "model": "af3", "metrics": {"iptm": {"value": 0.9}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE", "interface_check": "FAIL"}},
            {"row_id": "r2", "bundle_ref": "b1", "member_id": "m1", "model": "colabfold", "metrics": {"iptm": {"value": 0.1}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE", "interface_check": "FAIL"}},
        ],
    }
    wet_doc = {"plate_id": "P1", "batch_id": "B1", "construct_id": "C1", "sample_id": "S1", "condition": "pH7.4", "wells": ["A1"], "ec50_nm": 12.5}
    map_doc = {"mappings": [{"bundle_ref": "b1", "member_id": "m1", "construct_id": "C1", "sample_id": "S1", "condition": "pH7.4"}]}
    (p / "pred.json").write_text(json.dumps(pred_doc))
    (p / "wet.json").write_text(json.dumps(wet_doc))
    (p / "map.json").write_text(json.dumps(map_doc))

    t0 = time.perf_counter()
    res = assay_pack.bridge_calibrate({
        "run_id": "r1",
        "inputs": [
            {"role": "pred", "ref": "ref_p", "sha256": "a"*64, "path": str(p / "pred.json")},
            {"role": "wet", "ref": "ref_w", "sha256": "b"*64, "path": str(p / "wet.json")},
            {"role": "mapping", "ref": "ref_m", "sha256": "c"*64, "path": str(p / "map.json")},
        ],
        "params": {"metric": "iptm"},
    })
    dt_ms = (time.perf_counter() - t0) * 1000.0
    row = res["outputs"]["calibrated_table.json"]["content_json"]["rows"][0]
    print(json.dumps({"dt_ms": dt_ms, "row": row}))
"""
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", code,
                str(HARNESS_ROOT / "gx_libs" / "gx_bio_entity_pkg" / "src"),
                str(HARNESS_ROOT / "gx_libs" / "_packs" / "gx_bio_structure"),
                str(HARNESS_ROOT / "gx_libs" / "_packs" / "gx_bio_assay"),
            ],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        row = out["row"]
        self.assertEqual(row["pred_scores_by_model"], {"af3": 0.9, "colabfold": 0.1})
        self.assertAlmostEqual(row["pred_model_spread"], 0.8, places=6)
        self.assertTrue(row["pred_score_is_cross_model_mean"])
        self.assertEqual(row["interface_check_passed"], 0)
        self.assertIsNone(row["fit_version"])  # Missing fit_version NEVER fabricated!
        self.assertLess(out["dt_ms"], 20.0)

        # Verify CLI status & steer commands work cleanly out of the box!
        with tempfile.TemporaryDirectory(prefix="gx_v3_cli_") as td:
            env_cli = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{HARNESS_ROOT.parent}:{HARNESS_ROOT}"}
            p_st = subprocess.run([sys.executable, "-B", "-m", "gx_core.v3.cli", "status", "--workspace", td], capture_output=True, text=True, env=env_cli, timeout=15)
            self.assertEqual(p_st.returncode, 0, p_st.stderr)
            st_doc = json.loads(p_st.stdout)
            self.assertEqual(st_doc["run"]["status"], "ACTIVE")

            p_steer = subprocess.run([sys.executable, "-B", "-m", "gx_core.v3.cli", "steer", "--workspace", td, "--text", "Focus on interface contacts"], capture_output=True, text=True, env=env_cli, timeout=15)
            self.assertEqual(p_steer.returncode, 0, p_steer.stderr)
            self.assertTrue(json.loads(p_steer.stdout)["delivered"])

    def test_06_gpu_site_env_default_from_optional_outputs_seeds_local_paths_and_bio_discovery(self) -> None:
        """Closes Seat 1/2 P0-1, output contracts, ColabFold default_from, seed binding, local paths & bio lib discovery."""
        from gx_core.v3.catalog import parse_seeds
        from gx_core.v3.cli import open_v3_workspace

        with tempfile.TemporaryDirectory(prefix="gx_v3_t6_") as td:
            sess, rid = open_v3_workspace(Path(td), gpu_slots_db=Path(td) / "gpu_slots.db")
            try:
                sess.catalog._ensure_installed()
                # 1. Default workspace budget permits gpu_jobs & has real GpuAllocator; ALL 62 GPU methods reserve cleanly!
                self.assertIsNotNone(sess.engine.gpu_allocator)
                bud_doc = sess.budgets.state("default")
                self.assertIn("gpu_jobs", bud_doc["limits"])
                dummy = sess.artifacts.seal(rid, b"{}", media_type="application/json")
                gpu_specs = [s for s in sess.catalog._methods.values() if s.resources.get("gpu") is not None]
                self.assertGreaterEqual(len(gpu_specs), 60)
                for sp in gpu_specs:
                    edges = [{"role": r, "ref": dummy.ref} for r in sp.input_roles if r not in sp.optional_roles]
                    params = dict(sp.parameter_defaults)
                    for tok in sp.argv_template:
                        for pm in re.findall(r"\{param\.([A-Za-z0-9_-]+)\}", tok):
                            params.setdefault(pm, "x")
                    bc = sp.to_bound_call(run_id=rid, op_id=f"gpu_{sp.method_id}", edges=edges, params=params, ops=None, artifacts=sess.artifacts, store=sess.store, budget_ref="default")
                    # REAL Stage 0 ComputeEngine.submit() succeeds for ALL 62 GPU methods (zero BudgetExceeded: gpu_jobs!)
                    sub_j = sess.engine.submit(bc)
                    self.assertEqual(sub_j["status"], "CREATED")
                    sess.engine.cancel(sub_j["job_id"], reason="submit_smoke_check")
                # Verify 0/224 broken Python interpreters under auto-detected science-root!
                broken_py = [
                    sp.method_id for sp in sess.catalog._methods.values()
                    if sp.env_python and not os.access(sp.env_python, os.X_OK)
                ]
                self.assertEqual(broken_py, [], f"Broken interpreters: {broken_py[:10]}")

                # 1b. REAL bio tool `macrocycle-stage1-filter@10` on closed 6BEN (VERIFIED!) & open-ring 6BEN (SUCCEEDED, 3 outputs!)
                cif_6ben = HARNESS_ROOT / "tests" / "fixtures" / "phase1_portable" / "6ben" / "6BEN.cif"
                tgt_6ben = HARNESS_ROOT / "tests" / "fixtures" / "phase1_portable" / "6ben" / "target-6ben.json"
                cif_open = HARNESS_ROOT.parent / "acceptance" / "science_capabilities" / "structure_controls" / "materials" / "6BEN-minus-closure.cif"
                if cif_6ben.is_file() and tgt_6ben.is_file():
                    r_mc_ok = sess.dispatch("gx_run", {
                        "method": "macrocycle-stage1-filter",
                        "inputs": [
                            {"role": "structure", "path": str(cif_6ben)},
                            {"role": "target_spec", "path": str(tgt_6ben)},
                        ],
                    })
                    self.assertEqual(r_mc_ok["status"], "SUCCEEDED", r_mc_ok)
                    self.assertEqual(r_mc_ok["scientific_verdict"], "VERIFIED", r_mc_ok)
                    self.assertIn("passing-candidate.cif", r_mc_ok["outputs"])
                if cif_open.is_file() and tgt_6ben.is_file():
                    r_mc_open = sess.dispatch("gx_run", {
                        "method": "macrocycle-stage1-filter@10",
                        "inputs": [
                            {"role": "structure", "path": str(cif_open)},
                            {"role": "target_spec", "path": str(tgt_6ben)},
                        ],
                    })
                    self.assertEqual(r_mc_open["status"], "SUCCEEDED", r_mc_open)
                    self.assertGreaterEqual(len(r_mc_open["outputs"]), 3)
                    self.assertNotIn("passing-candidate.cif", r_mc_open["outputs"])

                # 2. Optional outputs & directory outputs excluded from required expected_outputs; @10 beats @9!
                mc10 = sess.catalog.resolve_method("macrocycle-stage1-filter")
                self.assertIsNotNone(mc10)
                self.assertEqual(mc10.capability_version, "macrocycle-stage1-filter@10")
                self.assertNotIn("passing-candidate.cif", mc10.expected_outputs)
                self.assertIn("candidate-cohort.json", mc10.expected_outputs)
                af3 = sess.catalog.resolve_method("af3-fold@3")
                self.assertIsNotNone(af3)
                self.assertNotIn("structures", af3.expected_outputs)

                # 3. ColabFold@4 single-input call auto-inherits msa_a3m from input via default_from!
                cf4 = sess.catalog.resolve_method("colabfold-af2-fold@4")
                self.assertIsNotNone(cf4)
                cf_bc = cf4.to_bound_call(
                    run_id=rid, op_id="cf4_single", edges=[{"role": "input", "ref": dummy.ref}],
                    params={}, ops=None, artifacts=sess.artifacts, store=sess.store, budget_ref="default",
                )
                self.assertIn("msa_a3m", [e.role for e in cf_bc.inputs])

                # 4. Heldout seeds ACTUALLY bind to execution --seed parameter, and Protenix '101,202' parses!
                self.assertEqual(parse_seeds("101,202"), [101, 202])
                af3_bc = af3.to_bound_call(
                    run_id=rid, op_id="af3_ho", edges=[{"role": "request", "ref": dummy.ref}],
                    params={}, ops=None, artifacts=sess.artifacts, store=sess.store, budget_ref="default",
                    effective_seeds=[77],
                )
                af3_rendered = sess.engine._render_argv(
                    {"argv_template": af3_bc.argv_template, "params": af3_bc.params, "env_python": af3_bc.env_python, "entry_script": af3_bc.entry_script},
                    [{"role": "request", "seq": 0, "staged_path": "/s/req.json"}], Path(td) / "o",
                )
                self.assertEqual(af3_rendered[af3_rendered.index("--seed") + 1], "77")

                # 5. Direct local file path in gx_run + plain argparse script without --out + helper import + bio lib import!
                (sess.work_dir / "helper_mod.py").write_text("FACTOR = 3\n", encoding="utf-8")
                (sess.work_dir / "vals.json").write_text("[2, 4]", encoding="utf-8")
                (sess.work_dir / "plain_arg.py").write_text(
                    "import argparse, json, helper_mod, assay_pack\n"
                    "from pathlib import Path\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--data', required=True)\n"
                    "ap.add_argument('--scale_k', type=int, default=1)\n"
                    "a = ap.parse_args()\n"
                    "vals = json.loads(Path(a.data).read_text())\n"
                    "print(json.dumps({'ans': sum(vals) * helper_mod.FACTOR * a.scale_k, 'has_assay': hasattr(assay_pack, 'bridge_calibrate')}))\n",
                    encoding="utf-8",
                )
                r_loc = sess.dispatch("gx_run", {"method": "plain_arg.py", "inputs": [{"role": "data", "path": "vals.json"}], "params": {"scale_k": 2}})
                self.assertEqual(r_loc["status"], "SUCCEEDED", r_loc)
                self.assertEqual(json.loads(r_loc["stdout_tail"]), {"ans": 36, "has_assay": True})

                # 6. Direct bio library import inside gx_exec + gx_find discovery!
                ex_bio = sess.dispatch("gx_exec", {"command": f"{sys.executable} -B -c \"import assay_pack, evaluation, views, gx_bio_entity; print('BIO_OK')\""})
                self.assertEqual(ex_bio["returncode"], 0, ex_bio["stderr"])
                self.assertIn("BIO_OK", ex_bio["stdout"])
                found_elisa = sess.dispatch("gx_find", {"query": "elisa"})
                self.assertTrue(any("assay_pack" in it["id"] for it in found_elisa["items"]))
                found_br = sess.dispatch("gx_find", {"kind": "bridge"})
                self.assertGreaterEqual(len(found_br["items"]), 2)
            finally:
                sess.close()
                sess.store.close()

    def test_07_async_wakeup_mid_turn_steer_thinking_protocol_crash_tool_repair_and_child_final(self) -> None:
        """Closes Seat 1/2 P0-2, P0-3, P0-4, and child final=True not closing parent Run."""
        import http.server
        import threading
        from gx_core.v3.agent_loop import OpenAICompatibleLLM

        with tempfile.TemporaryDirectory(prefix="gx_v3_t7_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 100, "cpu_seconds": 3600})
            eng = ComputeEngine(store, arts, bud, root / "jobs")
            run = store.create_run("proj-v3-t7")
            sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
            try:
                # 1. Async wait=False job auto-wakes AgentLoop with ZERO polling LLM calls & mid-turn PI steer arrives!
                (root / "work" / "slow_job.py").write_text(
                    "import json, sys, time\nfrom pathlib import Path\ntime.sleep(0.35)\n"
                    "out = Path(sys.argv[sys.argv.index('--out')+1])\n(out / 'done.json').write_text(json.dumps({'ok': 1}))\n",
                    encoding="utf-8",
                )
                seen_events = {"lead_calls": 0, "got_job_wakeup": False, "got_mid_steer": False}
                loop_ref: dict[str, ResearchAgentLoop] = {}

                def brain(messages, tools, *, seat_id="lead"):
                    if seat_id != "lead":
                        # Child calls gx_publish(final=True) -> MUST NOT close parent Run!
                        return {
                            "content": "Child sealing its own milestone.",
                            "tool_calls": [
                                {"id": "ch1", "name": "gx_send", "arguments": {"to": "lead", "text": "Child finding ready"}},
                                {"id": "ch2", "name": "gx_publish", "arguments": {"report": "Child sub-report.", "verdict": "INCONCLUSIVE", "final": True}},
                            ],
                        }
                    seen_events["lead_calls"] += 1
                    n = seen_events["lead_calls"]
                    joined = "\n".join(str(m.get("content", "")) for m in messages)
                    if n == 1:
                        # Inject PI steering MID-LLM-CALL!
                        loop_ref["loop"].send_pi_message("MID_TURN_PI_STEER")
                        return {
                            "content": "Launching async job and child seat.",
                            "reasoning_content": "thinking_step_1",
                            "tool_calls": [
                                {"id": "j1", "name": "gx_run", "arguments": {"method": "./slow_job.py", "wait": False}},
                                {"id": "d1", "name": "gx_delegate", "arguments": {"question": "Quick check", "kind": "subagent"}},
                            ],
                        }
                    if n == 2:
                        # Lead pauses with no tool calls while slow_job.py is still running -> MUST sleep & auto-wake!
                        return {"content": "Waiting for async job.", "tool_calls": []}
                    if "[Job finished]:" in joined:
                        seen_events["got_job_wakeup"] = True
                    if "MID_TURN_PI_STEER" in joined and "Child finding ready" in joined:
                        seen_events["got_mid_steer"] = True
                    return {"content": "All async results & steering received!", "tool_calls": []}

                loop = ResearchAgentLoop(sess, brain, issue="async-t7")
                loop_ref["loop"] = loop
                out = loop.run("Run async job and delegate child.", poll_interval_seconds=0.05, idle_wait_seconds=10.0)
                self.assertEqual(out["run_status"], "ACTIVE", "Child gx_publish(final=True) must NOT close parent Run!")
                self.assertTrue(seen_events["got_job_wakeup"], "Async wait=False job must auto-wake AgentLoop!")
                self.assertTrue(seen_events["got_mid_steer"], "Mid-turn PI steering & child message must be delivered!")
                self.assertEqual(seen_events["lead_calls"], 3, "Must make ZERO extra LLM calls while sleeping for job!")
                self.assertEqual(store.pending_outbox(run["run_id"]), [], "All delivered outbox items must be acked!")

                # Verify reasoning_content was preserved in persisted history!
                asst_evs = [
                    ev["payload"]["message"] for ev in scan_all_events(store, run["run_id"])
                    if ev["kind"] == "agent.message" and ev["payload"]["message"].get("role") == "assistant"
                ]
                self.assertTrue(any(m.get("reasoning_content") == "thinking_step_1" for m in asst_evs))

                # 2. Crash-resume repair for dangling tool_calls (simulates crash right after assistant tool_calls write!)
                with store.tx():
                    store.append(run["run_id"], "agent.message", "lead", {
                        "seat_id": "lead",
                        "message": {"role": "assistant", "content": "", "tool_calls": [{"id": "orphan_tc_1", "type": "function", "function": {"name": "gx_run", "arguments": "{}"}}]},
                    })
                rebuilt, _ = loop._reconstruct_messages("lead", "Run async job and delegate child.", blind=False)
                self.assertEqual(rebuilt[-1]["role"], "tool")
                self.assertEqual(rebuilt[-1]["tool_call_id"], "orphan_tc_1")

                # 3. OpenAICompatibleLLM preserves reasoning_content & handles truncated JSON without crashing!
                class _Handler(http.server.BaseHTTPRequestHandler):
                    def do_POST(self):
                        _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                        resp = {
                            "choices": [{
                                "message": {
                                    "role": "assistant", "content": None, "reasoning_content": "chain_of_thought_x",
                                    "tool_calls": [{"id": "bad1", "type": "function", "function": {"name": "gx_find", "arguments": "{\"query\": \"broken"}}],
                                }
                            }]
                        }
                        body = json.dumps(resp).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    def log_message(self, *args):
                        pass

                srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    client = OpenAICompatibleLLM(model="deepseek-reasoner", base_url=f"http://127.0.0.1:{srv.server_port}/v1")
                    r_llm = client([{"role": "user", "content": "hi"}], sess.tool_schemas(), seat_id="lead")
                    self.assertEqual(r_llm["reasoning_content"], "chain_of_thought_x")
                    self.assertIn("parse_error", r_llm["tool_calls"][0])
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                sess.close()
                store.close()

    def test_08_scientific_truth_auto_provenance_mismatched_job_units_filters_and_bio_bugs(self) -> None:
        """Closes Seat 1/2 P0-5, P0-6, 3-run transitive R15, refuting-only verdict, and 3 bio-truth bugs."""
        from gx_core.v3.catalog import V3VerifierRegistry
        from gx_core.v3.evidence import convert_unit, run_post_filter

        # 1. Units & post_filter fixes
        self.assertEqual(convert_unit(0.005, "µM", "nM"), (5.0, True))
        self.assertEqual(convert_unit(1.0, "μM", "nM"), (1000.0, True))
        self.assertEqual(convert_unit(5.0, "nM", "nm"), (None, False))  # concentration != length!
        pf_abs = run_post_filter([{"id": "a", "v": 0.1}, {"id": "b", "v": 0.9}], criteria_version="v1", metric="v", threshold=0.8, direction="abs_ge")
        self.assertEqual(pf_abs["passed_ids"], ["b"])
        pf_excl = run_post_filter(
            [{"id": "ok", "v": 0.9, "status": "VALID"}, {"id": "bad", "v": 0.95, "status": "FAILED"}, {"id": "ret", "v": 0.99, "retracted": True}],
            criteria_version="v2", metric="v", threshold=0.5, direction="ge",
        )
        self.assertEqual(pf_excl["passed_ids"], ["ok"])
        self.assertEqual(pf_excl["excluded_ids"], ["bad", "ret"])

        with tempfile.TemporaryDirectory(prefix="gx_v3_t8_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 200, "cpu_seconds": 3600})
            eng = ComputeEngine(store, arts, bud, root / "jobs", verifier_registry=V3VerifierRegistry())
            rA, rB, rC = store.create_run("rA"), store.create_run("rB"), store.create_run("rC")
            sA = ResearchSession(store, arts, bud, eng, run_id=rA["run_id"], work_dir=root / "wA", budget_ref="b1", load_installed_catalog=True)
            sB = ResearchSession(store, arts, bud, eng, run_id=rB["run_id"], work_dir=root / "wB", budget_ref="b1", load_installed_catalog=False)
            sC = ResearchSession(store, arts, bud, eng, run_id=rC["run_id"], work_dir=root / "wC", budget_ref="b1", load_installed_catalog=False)
            try:
                # 2. Multi-hop auto-provenance & mismatched job_id guard using REAL meter pipeline!
                window = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}
                raw_ref = arts.seal(rA["run_id"], json.dumps({
                    "site_id": "site-t8", "unit": "kWh", "window": window, "cadence_minutes": 30,
                    "expected_channels": ["ch_a", "ch_b"], "reported_loss_kwh": 0.0,
                    "intervals": [
                        {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
                        {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
                    ],
                }).encode("utf-8"), media_type="application/json").ref
                sA.record_source("raw_meter", raw_ref)
                spec1 = arts.seal(rA["run_id"], json.dumps({"site_id": "site-t8", "unit": "kWh", "window": window, "tolerance_kwh": 1.0, "expected_channels": ["ch_a", "ch_b"]}).encode("utf-8"), media_type="application/json").ref
                spec5 = arts.seal(rA["run_id"], json.dumps({"site_id": "site-t8", "unit": "kWh", "window": window, "tolerance_kwh": 5.0, "expected_channels": ["ch_a", "ch_b"]}).encode("utf-8"), media_type="application/json").ref

                j_in = sA.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw_ref}]})
                ts_ref = j_in["outputs"]["telemetry_series.json"]
                j_bad = sA.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": ts_ref}, {"role": "meter_spec", "ref": spec1}]})
                j_ok = sA.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": ts_ref}, {"role": "meter_spec", "ref": spec5}]})

                # Mismatched job_id: pairing CONTRADICTED balance.json with VERIFIED job_id MUST STILL BE CONTRADICTED!
                sA.record_observation({
                    "observation_id": "obs_mismatch", "issue": "mis", "supports": ["H_mis"],
                    "job_id": j_ok["job_id"], "output_ref": j_bad["outputs"]["balance.json"], "output_name": "balance.json",
                })
                pub_mis = sA.dispatch("gx_publish", {"report": "Trying to borrow j_ok verdict", "verdict": "SUPPORTED", "claims": ["H_mis"]}, issue="mis")
                self.assertFalse(pub_mis["sealed"])
                self.assertIn("obs_mismatch", pub_mis["contradicted_observations"])

                # Multi-hop auto-retraction with ZERO manual source_edges (only output_ref)!
                sA.record_observation({
                    "observation_id": "obs_auto_prov", "issue": "auto_r15", "supports": ["H_auto"],
                    "output_ref": j_ok["outputs"]["balance.json"],
                })
                self.assertTrue(sA.dispatch("gx_publish", {"report": "H_auto holds", "verdict": "SUPPORTED", "claims": ["H_auto"]}, issue="auto_r15")["sealed"])
                sA.retract_source("raw_meter", ref=raw_ref, reason="sensor_fault")
                self.assertFalse(sA.dispatch("gx_publish", {"report": "H_auto holds", "verdict": "SUPPORTED", "claims": ["H_auto"]}, issue="auto_r15")["sealed"])

                # 3. 3-hop cross-run retraction (rA -> rB -> rC) invalidates rA's cached publish!
                c_ref = arts.seal(rC["run_id"], b'{"c":1}').ref
                b_ref = arts.seal(rB["run_id"], b'{"b":1}').ref
                sC.record_source("src_C", c_ref)
                with store.tx():
                    store.append(rB["run_id"], "source.derived", "lead", {"origin_run": rB["run_id"], "ref": b_ref, "parent_edges": [{"origin_run": rC["run_id"], "source_id": "src_C", "ref": c_ref}]})
                sA.record_observation({"observation_id": "obs_3hop", "issue": "hop3", "supports": ["H3"], "source_edges": [{"origin_run": rB["run_id"], "ref": b_ref}]})
                self.assertTrue(sA.dispatch("gx_publish", {"report": "H3 supported", "verdict": "SUPPORTED", "claims": ["H3"]}, issue="hop3")["sealed"])
                sC.retract_source("src_C", ref=c_ref, reason="recalled_in_C")
                self.assertFalse(sA.dispatch("gx_publish", {"report": "H3 supported", "verdict": "SUPPORTED", "claims": ["H3"]}, issue="hop3")["sealed"])

                # 4. Refuting-only observation NEVER defaults to SUPPORTED and REFUTED never endorses H!
                sA.record_observation({"observation_id": "obs_only_ref", "issue": "ref_only", "refutes": ["H_bad"]})
                p_ref_def = sA.dispatch("gx_publish", {"report": "H_bad failed the experiment."}, issue="ref_only")
                self.assertTrue(p_ref_def["sealed"])
                self.assertEqual(p_ref_def["claim_verdict"], "REFUTED")
                self.assertEqual(p_ref_def["endorsed_hypotheses"], [])
            finally:
                sA.close(); sB.close(); sC.close(); store.close()

        # 5. Bio-truth library fixes in isolated subprocess (host stays 0 bio imports!)
        bio_code = r"""
import json, sys, tempfile
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2], sys.argv[3]]
import assay_pack, evaluation

# (a) Cross-representation score mixing prevented (scoreless ATP CIF must NOT steal 0.92 from unassessed LIG PDB!)
dedup = evaluation.deduplicate_prediction_bundle({
    "records": [
        {"observation_id": ["o1","af3","1","0"], "member_id": "m1", "model": "af3", "seed": 1, "sample": 0, "state": "unrelaxed",
         "format": "mmcif", "structure_ref": "cif_atp", "structure_sha256": "a"*64, "ligand_comp_ids": ["ATP"],
         "metrics": {}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE"}},
        {"observation_id": ["o1","af3","1","0"], "member_id": "m1", "model": "af3", "seed": 1, "sample": 0, "state": "unrelaxed",
         "format": "pdb", "structure_ref": "pdb_lig", "structure_sha256": "b"*64, "ligand_comp_ids": ["LIG"],
         "metrics": {"iptm": {"value": 0.92}}, "eligibility_by_purpose": {"general_downstream": "UNASSESSED"}},
    ]
}, raw_ref="b_raw")
assert dedup["records"][0]["canonical_structure_ref"] == "cif_atp"
assert dedup["records"][0]["metrics"] == {}, f"Leaked PDB metrics onto CIF: {dedup['records'][0]['metrics']}"

# (b) ELISA duplicate seeds counted as distinct models (equal-model-weighted mean) + sequential retraction preserves prior RETRACTED!
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    pred_doc = {"schema": "gx.bio.evaluation_table/1", "raw_ref": "b1", "rows": [
        {"row_id": "r1", "bundle_ref": "b1", "member_id": "m1", "model": "af3", "metrics": {"iptm": {"value": 0.9}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE"}},
        {"row_id": "r2", "bundle_ref": "b1", "member_id": "m1", "model": "af3", "metrics": {"iptm": {"value": 0.9}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE"}},
        {"row_id": "r3", "bundle_ref": "b1", "member_id": "m1", "model": "af2", "metrics": {"iptm": {"value": 0.1}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE"}},
        {"row_id": "r4", "bundle_ref": "b1", "member_id": "m2", "model": "af3", "metrics": {"iptm": {"value": 0.8}}, "eligibility_by_purpose": {"general_downstream": "ELIGIBLE"}},
    ]}
    w1 = {"plate_id": "P1", "batch_id": "B1", "construct_id": "C1", "sample_id": "S1", "condition": "pH7", "wells": ["A1"], "ec50_nm": 5.0}
    w2 = {"plate_id": "P1", "batch_id": "B1", "construct_id": "C2", "sample_id": "S2", "condition": "pH7", "wells": ["A2"], "ec50_nm": 25.0}
    mp = {"mappings": [
        {"bundle_ref": "b1", "member_id": "m1", "construct_id": "C1", "sample_id": "S1", "condition": "pH7"},
        {"bundle_ref": "b1", "member_id": "m2", "construct_id": "C2", "sample_id": "S2", "condition": "pH7"},
    ]}
    for fn, obj in (("pred.json", pred_doc), ("w1.json", w1), ("w2.json", w2), ("mp.json", mp)):
        (p / fn).write_text(json.dumps(obj))
    res = assay_pack.bridge_calibrate({"run_id": "r1", "inputs": [
        {"role": "pred", "ref": "rp", "sha256": "a"*64, "path": str(p / "pred.json")},
        {"role": "wet", "ref": "rw1", "sha256": "b"*64, "path": str(p / "w1.json")},
        {"role": "wet", "ref": "rw2", "sha256": "c"*64, "path": str(p / "w2.json")},
        {"role": "mapping", "ref": "rm", "sha256": "d"*64, "path": str(p / "mp.json")},
    ], "params": {"metric": "iptm"}})
    cal = res["outputs"]["calibrated_table.json"]["content_json"]
    m1_row = [r for r in cal["rows"] if r["member_id"] == "m1"][0]
    assert m1_row["pred_model_count"] == 2, m1_row
    assert m1_row["pred_row_count"] == 3, m1_row
    assert abs(m1_row["pred_score"] - 0.5) < 1e-6, m1_row
    cal1 = assay_pack.recompute_after_retraction(cal, retracted_refs=["rw1"])
    cal2 = assay_pack.recompute_after_retraction(cal1, retracted_refs=["rw2"])
    assert all(r["status"] == "RETRACTED" for r in cal2["rows"]), cal2["rows"]
print("BIO_TRUTH_OK")
"""
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", bio_code,
                str(HARNESS_ROOT / "gx_libs" / "gx_bio_entity_pkg" / "src"),
                str(HARNESS_ROOT / "gx_libs" / "_packs" / "gx_bio_structure"),
                str(HARNESS_ROOT / "gx_libs" / "_packs" / "gx_bio_assay"),
            ],
            capture_output=True, text=True, env={"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("BIO_TRUTH_OK", proc.stdout)

    def test_09_pass3_closures_af3_model_seeds_batch_crash_repair_op_id_retraction_and_final_guard(self) -> None:
        """Closes ALL remaining Pass 2 Seat 1 & Seat 2 items with zero added bureaucracy."""
        import inspect
        from gx_core.v3.catalog import V3VerifierRegistry

        # 1. Default idle_wait_seconds is None (never times out long GPU jobs at 300s!)
        sig = inspect.signature(ResearchAgentLoop.run)
        self.assertIsNone(sig.parameters["idle_wait_seconds"].default)

        with tempfile.TemporaryDirectory(prefix="gx_v3_t9_") as td:
            root = Path(td)
            store = open_store(root / "proj.db")
            arts = ArtifactStore(store, root / "objects")
            bud = BudgetLedger(store)
            bud.init_budget("b1", {"job_submissions": 200, "cpu_seconds": 3600, "gpu_jobs": 50, "gpu_minutes": 1000})
            eng = ComputeEngine(store, arts, bud, root / "jobs", verifier_registry=V3VerifierRegistry())
            r1, r2 = store.create_run("r1"), store.create_run("r2")
            s1 = ResearchSession(store, arts, bud, eng, run_id=r1["run_id"], work_dir=root / "w1", budget_ref="b1", load_installed_catalog=True)
            s2 = ResearchSession(store, arts, bud, eng, run_id=r2["run_id"], work_dir=root / "w2", budget_ref="b1", load_installed_catalog=False)
            try:
                # 2. AF3 heldout_seeds ACTUALLY patches `modelSeeds` inside the staged request JSON!
                af3 = s1.catalog.resolve_method("af3-fold@3")
                req_art = arts.seal(r1["run_id"], json.dumps({"name": "demo", "modelSeeds": [1], "sequences": []}).encode("utf-8"), media_type="application/json")
                bc_af3 = af3.to_bound_call(
                    run_id=r1["run_id"], op_id="af3_seed_77",
                    edges=[{"role": "request", "ref": req_art.ref}], params={}, ops=None,
                    artifacts=arts, store=store, budget_ref="b1", effective_seeds=[77],
                )
                patched_req = arts.read_json(bc_af3.inputs[0].ref, run_id=r1["run_id"])
                self.assertEqual(patched_req["modelSeeds"], [77])

                # 3. Batch crash-recovery (tc_A + tc_B in one turn): tc_A recovers its job, tc_B is NOT misattributed!
                (root / "w1" / "one.py").write_text("import json, sys\nfrom pathlib import Path\n(Path(sys.argv[sys.argv.index('--out')+1])/'a.json').write_text('{\"v\":1}')\n", encoding="utf-8")
                s1.dispatch("gx_run", {"method": "./one.py", "op_id": "tc:lead:tc_A"})
                with store.tx():
                    store.append(r1["run_id"], "agent.message", "lead", {
                        "seat_id": "lead",
                        "message": {
                            "role": "assistant", "content": "",
                            "tool_calls": [
                                {"id": "tc_A", "type": "function", "function": {"name": "gx_run", "arguments": "{\"method\":\"./one.py\"}"}},
                                {"id": "tc_B", "type": "function", "function": {"name": "gx_run", "arguments": "{\"method\":\"./one.py\"}"}},
                            ],
                        },
                    })
                loop = ResearchAgentLoop(s1, llm=lambda *a, **kw: {"content": "ok", "tool_calls": []})
                rebuilt, _ = loop._reconstruct_messages("lead", "go", blind=False)
                t_a = json.loads([m["content"] for m in rebuilt if m.get("tool_call_id") == "tc_A"][-1])
                t_b = json.loads([m["content"] for m in rebuilt if m.get("tool_call_id") == "tc_B"][-1])
                self.assertEqual(t_a["status"], "recovered_after_interruption")
                self.assertEqual(t_b["status"], "not_executed_before_interruption")
                self.assertNotIn("job_id", t_b)

                # 4. Fixed op_id after retraction MUST BLOCK; top-level gx_send.refs propagates R15; r2 obs does NOT pollute r1!
                src_ref = arts.seal(r1["run_id"], b'{"x":1}').ref
                s1.record_source("mat_1", src_ref)
                s1.dispatch("gx_send", {"to": "board", "text": "Supporting H_fixed", "refs": [src_ref], "observation": {"observation_id": "obs_ref_top", "supports": ["H_fixed"]}}, issue="fix_op")
                self.assertTrue(s1.gx_publish("H_fixed holds", verdict="SUPPORTED", claims=["H_fixed"], issue="fix_op", op_id="fixed_pub_1")["sealed"])
                s1.retract_source("mat_1", ref=src_ref, reason="bad_batch")
                self.assertFalse(s1.gx_publish("H_fixed holds", verdict="SUPPORTED", claims=["H_fixed"], issue="fix_op", op_id="fixed_pub_1")["sealed"])

                # Cross-run isolation: observation in r2 with same issue must NOT support H in r1!
                s2.record_observation({"observation_id": "obs_r2_only", "issue": "shared_iss", "supports": ["H_shared"]})
                self.assertFalse(s1.gx_publish("Trying to claim r2 obs", verdict="SUPPORTED", claims=["H_shared"], issue="shared_iss", related_stores=[(store, r2["run_id"])])["sealed"])

                # 5. folding_builder real symbol check in gx_find & gx_exec!
                brs = s1.dispatch("gx_find", {"kind": "bridge"})
                self.assertTrue(any(it["id"] == "bio.folding_builder.render_for_backend" for it in brs["items"]))
                ex_fb = s1.dispatch("gx_exec", {"command": f"{sys.executable} -B -c \"import folding_builder; assert callable(folding_builder.render_for_backend); print('FB_OK')\""})
                self.assertEqual(ex_fb["returncode"], 0, ex_fb["stderr"])
                self.assertIn("FB_OK", ex_fb["stdout"])

                # 6. Same-turn trailing tool call after gx_publish(final=True) is skipped AND second final=True is BLOCKED!
                marker = root / "w1" / "should_not_exist.txt"
                loop_fin = ResearchAgentLoop(s1, llm=lambda *a, **kw: {
                    "content": "Finalizing.",
                    "tool_calls": [
                        {"id": "f1", "name": "gx_publish", "arguments": {"report": "Final wrap.", "verdict": "INCONCLUSIVE", "final": True}},
                        {"id": "f2", "name": "gx_exec", "arguments": {"command": f"echo BAD > {marker}"}},
                    ],
                }, issue="fin_t9")
                out_fin = loop_fin.run("Finish up.")
                self.assertEqual(out_fin["run_status"], "COMPLETED")
                self.assertFalse(marker.exists(), "Trailing tool call after gx_publish(final=True) must NOT run!")
                self.assertFalse(s1.gx_publish("Second final!", verdict="INCONCLUSIVE", final=True, issue="fin_t9")["sealed"])
            finally:
                s1.close(); s2.close(); store.close()


if __name__ == "__main__":
    unittest.main()
