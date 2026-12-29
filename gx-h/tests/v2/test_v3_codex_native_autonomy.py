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
                self.assertEqual(len(sess.catalog._methods), 224)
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
                res_txt = json.loads(messages[-1]["content"])["stdout"]
                blind_checks["cannot_read_secret"] = "TOP_SECRET_LEAD_BIAS" not in res_txt
                blind_checks["read_bundle"] = '"a": 10' in res_txt
                return {
                    "content": "Submitting blind review.",
                    "tool_calls": [{"id": "b2", "name": "gx_send", "arguments": {"to": "lead", "text": "Blind check verified a=10, b=2."}}],
                }

            loop1 = ResearchAgentLoop(sess, mock_brain, issue="auto-e2e")
            out1 = loop1.run("Test hypothesis H_diff autonomously.")
            self.assertEqual(out1["run_status"], "ACTIVE")
            self.assertTrue(blind_checks["cannot_read_secret"], "Blind seat MUST NOT read lead workspace secret!")
            self.assertTrue(blind_checks["read_bundle"], "Blind seat MUST read de-identified bundle!")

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


if __name__ == "__main__":
    unittest.main()
