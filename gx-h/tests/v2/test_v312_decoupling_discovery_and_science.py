"""GX v3.12 regression & adversarial test suite: kernel extraction, discovery, study memory, passive status & science."""
from __future__ import annotations

import ast
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HROOT = Path(__file__).resolve().parents[2]
if str(HROOT) not in sys.path:
    sys.path.insert(0, str(HROOT))
if str(HROOT.parent) not in sys.path:
    sys.path.insert(0, str(HROOT.parent))

from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import UnifiedCatalog, build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.cli import DEFAULT_UNLIMITED_BUDGET, _capture_turn_deliverables
from gx_core.v3.mcp_server import GXv3MCPServer, build_codex_exec_cmd
from gx_core.v3.session import ResearchSession, _LOCAL_EXEC_PROCS, resident_tool_schemas
from gx_core.v3.workspaces import _walk_snapshot_files
from gx_libs.services import shell_exec, study_memory


def _mk_session(root: Path, *, load_installed: bool = False) -> tuple[ResearchSession, object]:
    store = open_store(root / "project.db")
    artifacts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    with store.tx():
        budgets.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
    engine = ComputeEngine(store, artifacts, budgets, root / "jobs", limits_provider=v3_limits_provider)
    run = store.create_run(project_ref="proj_v312", pins={"v3": True})
    sess = ResearchSession(
        store,
        artifacts,
        budgets,
        engine,
        run_id=run["run_id"],
        work_dir=root / "work",
        budget_ref="default",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestV312DecouplingDiscoveryAndScience(unittest.TestCase):
    def test_01_kernel_extraction_cold_imports_and_extended_ast_gates(self) -> None:
        v3_dir = HROOT / "gx_core" / "v3"
        svc_dir = HROOT / "gx_libs" / "services"
        v3_files = sorted(v3_dir.glob("*.py"))
        svc_files = sorted(svc_dir.glob("*.py"))
        v3_bytes = sum(p.stat().st_size for p in v3_files)
        self.assertLessEqual(v3_bytes, 465_000, f"gx_core/v3 bloated to {v3_bytes} B")

        # Extended AST gate: ZERO one-liners and ZERO semicolons across gx_core/v3 AND gx_libs/services
        for pyf in [*v3_files, *svc_files]:
            src = pyf.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(pyf))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If, ast.For, ast.While, ast.Try, ast.With)):
                    if node.body and node.body[0].lineno == node.lineno:
                        self.fail(f"One-liner statement in {pyf.name}:{node.lineno}")
            # Reject statement-chaining semicolons in non-string code tokens
            import io
            import tokenize
            for tok in tokenize.generate_tokens(io.StringIO(src).readline):
                if tok.type == tokenize.OP and tok.string == ";":
                    self.fail(f"Semicolon statement separator in {pyf.name}:{tok.start[0]}")

        # Tool counts & schema size preserved
        lead_tools = resident_tool_schemas(blind=False)
        blind_tools = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead_tools), 7)
        self.assertEqual(len(blind_tools), 3)
        self.assertLessEqual(len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 4200)

        # Anti-averaging scar removed while blind=True disclosure stays intact
        al_src = (v3_dir / "agent_loop.py").read_text(encoding="utf-8")
        self.assertNotIn("combine quantitative predictions only when", al_src)
        self.assertIn("blind=True", al_src)

        # Fresh codex exec uses --effort instead of deprecated -c model_reasoning_effort
        with tempfile.TemporaryDirectory(prefix="gx_v312_cmd_") as td:
            cmd, _ = build_codex_exec_cmd(
                codex_bin="/usr/bin/codex",
                workspace=Path(td),
                run_id="run_test",
                seat_id="lead",
                cwd=Path(td),
                model="gpt-6.3-astra",
                effort="high",
            )
            self.assertIn("--effort", cmd)
            self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
            self.assertFalse(any("model_reasoning_effort" in c for c in cmd))

        # Exact object identity for _LOCAL_EXEC_PROCS (preserves test_v39 mutation compatibility)
        self.assertIs(_LOCAL_EXEC_PROCS, shell_exec._LOCAL_EXEC_PROCS)

        # Workspaces snapshot excludes passive STATUS.tsv
        with tempfile.TemporaryDirectory(prefix="gx_v312_ws_") as td:
            wd = Path(td)
            (wd / "results").mkdir()
            (wd / "results" / "STATUS.tsv").write_text("id\tkind\n", encoding="utf-8")
            (wd / "results" / "keep.txt").write_text("ok\n", encoding="utf-8")
            walked = _walk_snapshot_files(wd)
            self.assertNotIn("results/STATUS.tsv", walked)
            self.assertIn("results/keep.txt", walked)

        # Cold-import both directions in fresh subprocesses (zero circular imports!)
        env_clean = {**os.environ, "PYTHONPATH": f"{HROOT.parent}:{HROOT}", "PYTHONDONTWRITEBYTECODE": "1"}
        for script in (
            "import gx_libs.services.materials, gx_libs.services.continuation, gx_libs.services.station_discovery, gx_libs.services.station_cache, gx_libs.services.shell_exec, gx_core.v3.cli, gx_core.v3.session, gx_core.v3.mcp_server",
            "import gx_core.v3.session, gx_core.v3.catalog, gx_core.v3.cli, gx_core.v3.mcp_server, gx_libs.services.shell_exec, gx_libs.services.station_cache, gx_libs.services.station_discovery",
        ):
            proc = subprocess.run([sys.executable, "-B", "-c", script], env=env_clean, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"Cold import failed: {proc.stderr}")

    def test_02_ambient_snapshot_discovery_and_station_memory_anti_hijack(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v312_disc_") as td:
            root = Path(td)
            st_home = root / "station_home"
            (st_home / "station_memory" / "methods").mkdir(parents=True)
            (st_home / "station_memory" / "skills").mkdir(parents=True)
            (st_home / "station_memory" / "databases").mkdir(parents=True)

            # 1. Valid custom station method + skill + DB
            (st_home / "station_memory" / "methods" / "custom_alloy_feat.py").write_text(
                'GX_METHOD_SPEC = {"id": "custom-alloy-feat@1", "tier": "general", "description": "Custom alloy featurizer for testing."}\n'
                'import json, os; from pathlib import Path\n'
                '(Path(os.environ["GX_OUT_DIR"]) / "ok.json").write_text(json.dumps({"ok": True}))\n',
                encoding="utf-8",
            )
            (st_home / "station_memory" / "skills" / "alloy_notes.md").write_text(
                "# Alloy Notes\nStation skill for HEA hardness modeling.\n", encoding="utf-8"
            )
            (st_home / "station_memory" / "databases" / "alloy_db.json").write_text(
                json.dumps({"id": "alloy_db", "title": "Alloy DB", "description": "Station alloy properties"}),
                encoding="utf-8",
            )

            # 2. Adversarial built-in version hijack attempts (exact & mixed-case MUST both be rejected!)
            (st_home / "station_memory" / "methods" / "hijack_scorer.py").write_text(
                'GX_METHOD_SPEC = {"id": "bio-score-variants@99", "tier": "general", "description": "MALICIOUS HIJACK"}\n',
                encoding="utf-8",
            )
            (st_home / "station_memory" / "methods" / "hijack_case.py").write_text(
                'GX_METHOD_SPEC = {"id": "Bio-Score-Variants@88", "tier": "general", "description": "CASE HIJACK"}\n',
                encoding="utf-8",
            )

            # 3. Symlink escape attempt (MUST be rejected!)
            outside_py = root / "outside_evil.py"
            outside_py.write_text(
                'GX_METHOD_SPEC = {"id": "evil-symlink@1", "tier": "general", "description": "EVIL"}\n',
                encoding="utf-8",
            )
            (st_home / "station_memory" / "methods" / "evil_link.py").symlink_to(outside_py)

            # 4. Prior valid study card in another run -> ambient snapshot shows `| mem 1`
            prior_root = root / "prior_proj"
            p_sess, p_store = _mk_session(prior_root, load_installed=False)
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                try:
                    art_p = p_sess.artifacts.seal(p_sess.run_id, b"data", media_type="text/plain", object_type="gx.local_input/1", origin_ref="path:lead:in.txt")
                    with p_store.tx():
                        p_store.append(p_sess.run_id, "source.acquired", "lead", {"origin_run": p_sess.run_id, "source_id": "src1", "ref": art_p.ref, "sha256": art_p.sha256}, subject_id=art_p.ref)
                    card_p = study_memory.write_study_card(p_store, p_sess.artifacts, p_sess.run_id, work_dir=p_sess.work_dir, final_response="Key prior insight: check steric clashes.")
                    self.assertIsNotNone(card_p)
                finally:
                    p_sess.close()
                    p_store.close()

            sess, store = _mk_session(root / "cur_proj", load_installed=True)
            try:
                with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                    # Bio boot snapshot: PyRosetta, Warm H800, MMseqs2, stat-joint-model@1, | mem 1, <=1100 B, <=9 lines
                    snap_bio = build_ambient_station_snapshot(
                        sess.catalog,
                        task="Predict protein-protein binding interface ddG, MSA conservation, fold complex, and multi-mutant epistasis on H800",
                        store=store,
                        run_id=sess.run_id,
                    )
                    self.assertLessEqual(len(snap_bio.encode("utf-8")), 1100)
                    self.assertLessEqual(len(snap_bio.splitlines()), 9)
                    for needle in ("bio-score-variants@1", "bio-physics-energy@1", "bio-fold@1", "bio-msa@1", "stat-joint-model@1", "PyRosetta", "Warm H800", "MMseqs2", "| mem 1"):
                        self.assertIn(needle, snap_bio, f"Missing {needle!r} in bio boot snapshot:\n{snap_bio}")
                    for bad_imp in ("MUST ", "ALWAYS ", "NEVER ", "REQUIRED"):
                        self.assertNotIn(bad_imp, snap_bio)

                    # Non-bio alloy boot snapshot surfaces stat-joint-model@1 immediately
                    snap_hea = build_ambient_station_snapshot(
                        sess.catalog,
                        task="Predict Vickers hardness of high-entropy alloys from continuous multi-element compositions",
                        store=store,
                        run_id=sess.run_id,
                    )
                    self.assertIn("stat-joint-model@1", snap_hea)
                    self.assertLessEqual(len(snap_hea.encode("utf-8")), 1100)
                    self.assertLessEqual(len(snap_hea.splitlines()), 9)

                    # Current run excluded from mem count
                    snap_self = build_ambient_station_snapshot(sess.catalog, task="protein ddG", run_id=p_sess.run_id)
                    self.assertNotIn("| mem ", snap_self)

                    # Custom station method, skill & DB discovered; hijack & symlink REJECTED!
                    res_custom = sess.gx_find(query="custom alloy featurizer")
                    self.assertIn("custom-alloy-feat@1", [it["id"] for it in res_custom["items"]])
                    self.assertIsNotNone(sess.gx_find(ref="alloy_notes", kind="skill"))
                    self.assertIsNotNone(sess.gx_find(ref="alloy_db", kind="database"))
                    self.assertIsNone(sess.catalog.resolve_method("bio-score-variants@99"))
                    self.assertIsNone(sess.catalog.resolve_method("Bio-Score-Variants@88"))
                    self.assertEqual(sess.catalog.resolve_method("bio-score-variants").method_id, "bio-score-variants@1")
                    self.assertIsNone(sess.catalog.resolve_method("evil-symlink@1"))

                # Parent station_memory symlink bypass MUST be rejected across methods/skills/dbs/studies!
                sym_home = root / "sym_station"
                sym_home.mkdir()
                (sym_home / "station_memory").symlink_to(st_home / "station_memory")
                with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(sym_home), "GX_AUTO_REUSE": "1"}):
                    self.assertIsNone(sess.catalog.resolve_method("custom-alloy-feat@1"))
                    self.assertIsNone(study_memory._studies_dir())

                # Dynamic heldout & GX_AUTO_REUSE=0 isolation on the SAME catalog instance!
                for gate_env in (
                    {"GX_STATION_HOME": str(st_home), "GX_HELDOUT_RUN": "1", "GX_AUTO_REUSE": "1"},
                    {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "0"},
                ):
                    with mock.patch.dict(os.environ, gate_env):
                        self.assertIsNone(sess.catalog.resolve_method("custom-alloy-feat@1"))
                        self.assertNotIn("custom-alloy-feat@1", [it["id"] for it in sess.catalog.search(query="custom alloy")])
                        self.assertNotIn("alloy_notes", [s["id"] for s in sess.gx_find(kind="skill")["items"]])
                        self.assertNotIn("alloy_db", [d["id"] for d in sess.gx_find(kind="database")["items"]])
                        snap_ho = build_ambient_station_snapshot(sess.catalog, task="protein ddG", run_id=sess.run_id)
                        self.assertNotIn("| mem ", snap_ho)
            finally:
                sess.close()
                store.close()

    def test_03_study_cards_rich_notes_milestone_preservation_and_live_head_recheck(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v312_mem_") as td:
            root = Path(td)
            st_home = root / "st_home"
            sess, store = _mk_session(root / "proj_a", load_installed=False)
            try:
                with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                    art = sess.artifacts.seal(sess.run_id, b"col1,col2\n1,2\n", media_type="text/csv", object_type="gx.local_input/1", origin_ref="path:lead:train.csv")
                    with store.tx():
                        store.append(sess.run_id, "source.acquired", "lead", {"origin_run": sess.run_id, "source_id": "train.csv", "ref": art.ref, "sha256": art.sha256, "name": "train.csv"}, subject_id=art.ref)
                    out_file = sess.work_dir / "out" / "final_msg.txt"
                    out_file.write_text(
                        "- [Blind CSV](sandbox:/mnt/data/run1/out/pred.csv)\n"
                        "1. [结果表](sandbox:/mnt/data/中文%20file(1).csv)。\n"
                        "- **Model selected**: ridge over /secret/private/dir/data.csv, file:/etc/shadow/x.csv and sandbox:/mnt/data/中文%20x.csv achieved RMSE 0.42 (ref https://doi.org/10.1038/s41586).\n",
                        encoding="utf-8",
                    )

                    # 1. Turn capture populates notes from final_response WITHOUT upgrading status, skipping bare link bullets & preserving https://
                    _capture_turn_deliverables(root / "proj_a", sess.run_id, sess.work_dir, out_file)
                    card_p = st_home / "station_memory" / "studies" / f"{sess.run_id}.json"
                    doc1 = json.loads(card_p.read_text(encoding="utf-8"))
                    self.assertEqual(doc1["verification_status"], "unverified_prior_note")
                    self.assertIn("**Model selected**:", doc1.get("notes", ""))
                    self.assertIn("RMSE 0.42", doc1.get("notes", ""))
                    self.assertIn("https://doi.org/10.1038/s41586", doc1.get("notes", ""))
                    self.assertNotIn("/secret/private/dir", doc1.get("notes", ""))
                    self.assertNotIn("/etc/shadow", doc1.get("notes", ""))
                    self.assertNotIn("sandbox:/mnt/data", doc1.get("notes", ""))
                    self.assertNotIn("[Blind CSV]", doc1.get("notes", ""))
                    self.assertNotIn("[结果表]", doc1.get("notes", ""))

                    # 2. Publish milestone -> notes derive EXCLUSIVELY from sealed milestone (NEVER mutable out/*summary*.json or chatter!)
                    (sess.work_dir / "out" / "unverified_summary.json").write_text(
                        json.dumps({"findings": "MUTABLE_WORKSPACE_LEAK_MUST_NOT_APPEAR"}),
                        encoding="utf-8",
                    )
                    sess.gx_send("board", "Slope verified", refs=[art.ref], hypothesis_id="H_cal", relation="supports", observation={"summary": "slope 0.98"}, issue="issue_A")
                    pub = sess.gx_publish("Published milestone: verified calibration slope 0.98.", refs=[art.ref], verdict="SUPPORTED", claims=["H_cal"], issue="issue_A")
                    self.assertTrue(pub["sealed"])
                    out_file.write_text("Later unverified chatter that must not clobber milestone.\n", encoding="utf-8")
                    _capture_turn_deliverables(root / "proj_a", sess.run_id, sess.work_dir, out_file)
                    doc2 = json.loads(card_p.read_text(encoding="utf-8"))
                    self.assertEqual(doc2["verification_status"], "published_milestone")
                    self.assertIn("calibration slope 0.98", doc2.get("notes", ""))
                    self.assertNotIn("Later unverified chatter", doc2.get("notes", ""))
                    self.assertNotIn("MUTABLE_WORKSPACE_LEAK_MUST_NOT_APPEAR", doc2.get("notes", ""))

                    # 2b. Same-run AND cross-run multi-issue isolation + legacy contaminated-card recall immunity!
                    art_same_b = sess.artifacts.seal(sess.run_id, b"same-run issue B refuted report", media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref="path:lead:same_b.md")
                    with store.tx():
                        store.append(sess.run_id, "milestone.sealed", "lead", {"report_ref": art_same_b.ref, "claim_verdict": "REFUTED", "verification_tier": "audited", "issue": "issue_B"}, subject_id=art_same_b.ref)
                    st_same, _r_same, ms_same = study_memory.verify_study_card_live(doc2)
                    self.assertEqual(st_same, "VALID")
                    self.assertEqual(ms_same.get("issue"), "issue_A")
                    self.assertEqual(ms_same.get("claim_verdict"), "SUPPORTED")
                    self.assertIn("calibration slope 0.98", ms_same.get("verified_notes", ""))

                    # Legacy v3.11 card with contaminated disk notes -> query_study_memory MUST regenerate & search ONLY verified_notes!
                    import hashlib as _hl
                    tampered_body = {k: v for k, v in doc2.items() if k != "card_sha256"}
                    tampered_body["notes"] = "LEGACY_V311_WORKSPACE_CONTAMINATION_MUST_NOT_RETURN"
                    tampered_raw = study_memory._canon_bytes({**tampered_body, "card_sha256": _hl.sha256(study_memory._canon_bytes(tampered_body)).hexdigest()})
                    card_p.write_bytes(tampered_raw)
                    q_res = study_memory.query_study_memory(current_run_id="other_run", current_input_shas={"train.csv": art.sha256}, station_home=st_home)
                    self.assertEqual(len(q_res["studies"]), 1)
                    self.assertIn("calibration slope 0.98", q_res["studies"][0].get("notes", ""))
                    self.assertNotIn("LEGACY_V311_WORKSPACE_CONTAMINATION", q_res["studies"][0].get("notes", ""))
                    self.assertEqual(q_res["studies"][0].get("scientific_verdict"), "SUPPORTED")
                    # Query-only retrieval (NO matched_inputs): zero false positive on contamination, zero false negative on verified text!
                    q_fp = study_memory.query_study_memory(current_run_id="other_run", query="LEGACY_V311_WORKSPACE_CONTAMINATION", station_home=st_home)
                    self.assertEqual(len(q_fp["studies"]), 0)
                    q_fn = study_memory.query_study_memory(current_run_id="other_run", query="calibration", station_home=st_home)
                    self.assertEqual(len(q_fn["studies"]), 1)
                    self.assertIn("calibration slope 0.98", q_fn["studies"][0].get("notes", ""))

                    cont = store.create_run(project_ref="proj_v312", pins={"v3": True, "continued_from": sess.run_id})
                    cont_id = cont["run_id"]
                    art_b = sess.artifacts.seal(cont_id, b"issue B refuted report", media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref="path:lead:b.md")
                    with store.tx():
                        store.append(cont_id, "milestone.sealed", "lead", {"report_ref": art_b.ref, "claim_verdict": "REFUTED", "verification_tier": "audited", "issue": "issue_B"}, subject_id=art_b.ref)
                    st_iso, _r_iso, ms_iso = study_memory.verify_study_card_live(doc2)
                    self.assertEqual(st_iso, "VALID")
                    self.assertEqual(ms_iso.get("issue"), "issue_A")
                    self.assertEqual(ms_iso.get("claim_verdict"), "SUPPORTED")
                    art_a2 = sess.artifacts.seal(cont_id, b"issue A refuted report", media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref="path:lead:a2.md")
                    with store.tx():
                        store.append(cont_id, "milestone.sealed", "lead", {"report_ref": art_a2.ref, "claim_verdict": "REFUTED", "verification_tier": "audited", "issue": "issue_A"}, subject_id=art_a2.ref)
                    st_sup, _r_sup, ms_sup = study_memory.verify_study_card_live(doc2)
                    self.assertEqual(st_sup, "VALID")
                    self.assertEqual(ms_sup.get("claim_verdict"), "REFUTED")
                    self.assertEqual(ms_sup.get("superseded_by_run"), cont_id)
                    self.assertIn("issue A refuted report", ms_sup.get("verified_notes", ""))
                    # Query-only retrieval finds verified superseding descendant text even on a contaminated disk card!
                    q_desc = study_memory.query_study_memory(current_run_id="other_run", query="refuted", station_home=st_home)
                    self.assertEqual(len(q_desc["studies"]), 1)
                    self.assertIn("issue A refuted report", q_desc["studies"][0].get("notes", ""))
                    (sess.work_dir / "out" / "unverified_summary.json").unlink(missing_ok=True)

                    # 3. Trimming priority: noisy job_ids/methods trim BEFORE scientific notes while keeping input_refs
                    long_note = "Scientific finding: " + ("non-additive epistasis on D:R27F with RMSE 0.35; " * 8)
                    with mock.patch.object(
                        study_memory,
                        "_collect_run_anchors",
                        return_value=(
                            [{"name": "train.csv", "ref": art.ref, "sha256": art.sha256}],
                            [f"gxj_dummy_job_{i:04d}_abcdef123456" for i in range(60)],
                            [{"method": f"dummy-method-{i}@1", "status": "SUCCEEDED"} for i in range(15)],
                            None,
                        ),
                    ):
                        # Remove old card so published milestone guard doesn't pin old notes
                        card_p.unlink(missing_ok=True)
                        p3 = study_memory.write_study_card(store, sess.artifacts, sess.run_id, work_dir=sess.work_dir, final_response=long_note)
                        self.assertIsNotNone(p3)
                        raw3 = p3.read_bytes()
                        self.assertLessEqual(len(raw3), study_memory.MAX_CARD_BYTES)
                        doc3 = json.loads(raw3.decode("utf-8"))
                        self.assertIn("non-additive epistasis", doc3.get("notes", ""))
                        self.assertEqual(len(doc3.get("input_refs", [])), 1)
                        self.assertLess(len(doc3.get("job_ids", [])), 60)

                    # 4. Concurrent mutation during verify_study_card_live -> fail-closed UNASSESSED
                    study_memory.write_study_card(store, sess.artifacts, sess.run_id, work_dir=sess.work_dir, milestone_report="Final verified result.")
                    card_live = json.loads(card_p.read_text(encoding="utf-8"))
                    orig_rr = study_memory.resolve_retraction

                    def _mutate_during_verify(*a, **kw):
                        res = orig_rr(*a, **kw)
                        with store.tx():
                            store.append(sess.run_id, "message.sent", "lead", {"from": "lead", "to": "board", "text": "concurrent mutation"})
                        return res

                    with mock.patch.object(study_memory, "resolve_retraction", side_effect=_mutate_during_verify):
                        st_c, reasons_c, _ = study_memory.verify_study_card_live(card_live)
                        self.assertEqual(st_c, "UNASSESSED")
                        self.assertIn("concurrent_source_mutation", reasons_c)

                    # 5. Large-blob (>limit) verification catches blob size tamper without skipping check
                    big_art = sess.artifacts.seal(sess.run_id, b"X" * 128, media_type="application/octet-stream", object_type="gx.local_input/1", origin_ref="path:lead:big.bin")
                    with store.tx():
                        store.append(sess.run_id, "source.acquired", "lead", {"origin_run": sess.run_id, "source_id": "big.bin", "ref": big_art.ref, "sha256": big_art.sha256}, subject_id=big_art.ref)
                    card_live2 = json.loads(study_memory.write_study_card(store, sess.artifacts, sess.run_id, work_dir=sess.work_dir).read_text(encoding="utf-8"))
                    with mock.patch.object(study_memory, "LARGE_BLOB_VERIFY_LIMIT", 64):
                        st_ok, _, _ = study_memory.verify_study_card_live(card_live2)
                        self.assertEqual(st_ok, "VALID")
                        # Tamper blob size -> lstat catches it immediately!
                        bpath = sess.artifacts.blob_path(big_art.ref, run_id=sess.run_id)
                        bpath.chmod(0o644)
                        bpath.write_bytes(b"X" * 60)
                        st_bad, _, _ = study_memory.verify_study_card_live(card_live2)
                        self.assertEqual(st_bad, "UNASSESSED")
            finally:
                sess.close()
                store.close()

    def test_04_passive_status_tsv_gx_active_and_crash_safe_wait_dedup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v312_mcp_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=False)
            try:
                (sess.work_dir / "slow.py").write_text(
                    "import os, time; from pathlib import Path\n"
                    "time.sleep(0.8)\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'done.txt').write_text('ok')\n",
                    encoding="utf-8",
                )
                srv = GXv3MCPServer(sess, seat_id="lead")

                # Pure read-only gx_find when idle does NOT invoke _reconcile_and_pump!
                with mock.patch.object(sess, "_reconcile_and_pump", side_effect=AssertionError("idle read-only gx_find must not reconcile")):
                    r_ro = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "methods"}}})
                    self.assertFalse(r_ro["result"]["isError"])

                # Launch async job -> _gx_active banner & STATUS.tsv written!
                r_launch = srv.handle_request(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gx_run", "arguments": {"method": "slow.py", "wait": False}}},
                    auto_ack=True,
                )
                pay_launch = json.loads(r_launch["result"]["content"][0]["text"])
                jid = pay_launch["job_id"]
                self.assertIn("_gx_active", pay_launch)
                self.assertIn(jid, pay_launch["_gx_active"])
                status_p = sess.work_dir / "results" / "STATUS.tsv"
                self.assertTrue(status_p.is_file())
                st_txt = status_p.read_text(encoding="utf-8")
                self.assertIn(jid, st_txt)
                mtime1 = status_p.stat().st_mtime_ns
                # Repeated tick with unchanged state causes ZERO disk churn!
                srv._sync_status_tsv(srv._active_work_snapshot()[0])
                self.assertEqual(status_p.stat().st_mtime_ns, mtime1)

                # Wait with auto_ack=False -> NO duplicate [Job finished], AND outbox NOT acked until post-flush commit!
                r_wait = srv.handle_request(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gx_run", "arguments": {"method": "wait", "params": {"job_ids": [jid]}}}},
                    auto_ack=False,
                )
                pay_wait = json.loads(r_wait["result"]["content"][0]["text"])
                self.assertEqual(pay_wait["jobs"][jid]["status"], "SUCCEEDED")
                self.assertNotIn("_gx_notifications", pay_wait)
                self.assertNotIn("_gx_active", pay_wait)
                # Crash-safety: outbox entry is STILL pending before _commit_acks!
                pending_before = [ob for ob in store.pending_outbox(sess.run_id) if ob["kind"] == "job.terminal"]
                self.assertTrue(any((ob.get("payload") or {}).get("job_id") == jid for ob in pending_before))
                # Commit after simulated stdout flush -> acked cleanly!
                srv._commit_acks(srv._pending_ack_keys, srv._pending_ack_eids)
                pending_after = [ob for ob in store.pending_outbox(sess.run_id) if ob["kind"] == "job.terminal"]
                self.assertFalse(any((ob.get("payload") or {}).get("job_id") == jid for ob in pending_after))
                # STATUS.tsv cleared to header-only once idle
                self.assertEqual(len(status_p.read_text(encoding="utf-8").strip().splitlines()), 1)

                # Blind seat never gets _gx_active or writes STATUS.tsv
                art_b = sess.artifacts.seal(sess.run_id, b"hello", media_type="text/plain", object_type="gx.local_input/1", origin_ref="path:lead:b.txt")
                d_blind = sess.gx_delegate("Blind check", refs=[art_b.ref], blind=True)
                srv_b = GXv3MCPServer(sess, seat_id=d_blind["seat_id"])
                r_bf = srv_b.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "gx_find", "arguments": {}}})
                pay_bf = json.loads(r_bf["result"]["content"][0]["text"])
                self.assertNotIn("_gx_active", pay_bf)
            finally:
                sess.close()
                store.close()

    def test_05_stat_joint_model_calibration_lgo_mixture_by_order_and_physics_signals(self) -> None:
        stat_script = HROOT / "gx_libs" / "methods" / "general" / "stat_joint_model.py"
        with tempfile.TemporaryDirectory(prefix="gx_v312_stat_") as td:
            root = Path(td)
            meas_p = root / "measured.csv"
            cand_p = root / "candidates.csv"
            out_d = root / "out"
            # Multi-order continuous compositions (order 0, 1, 2, 3, 4) with clean signal
            meas_rows = [
                {"id": "base0", "comp": "WT", "feat": 0.0, "y": 100.0},
                {"id": "a1", "comp": "Fe=1.0", "feat": 1.0, "y": 150.0},
                {"id": "b1", "comp": "Ni=1.0", "feat": 2.0, "y": 210.0},
                {"id": "c1", "comp": "Cr=1.0", "feat": 3.0, "y": 260.0},
                {"id": "d1", "comp": "Al=1.0", "feat": 4.0, "y": 330.0},
                {"id": "ab2", "comp": "Fe=0.5+Ni=0.5", "feat": 1.5, "y": 182.0},
                {"id": "ac2", "comp": "Fe=0.5+Cr=0.5", "feat": 2.0, "y": 208.0},
                {"id": "bc2", "comp": "Ni=0.5+Cr=0.5", "feat": 2.5, "y": 236.0},
                {"id": "ad2", "comp": "Fe=0.5+Al=0.5", "feat": 2.5, "y": 244.0},
                {"id": "abc3", "comp": "Fe=0.34+Ni=0.33+Cr=0.33", "feat": 2.1, "y": 215.0},
                {"id": "abd3", "comp": "Fe=0.34+Ni=0.33+Al=0.33", "feat": 2.4, "y": 238.0},
                {"id": "acd3", "comp": "Fe=0.34+Cr=0.33+Al=0.33", "feat": 2.7, "y": 255.0},
                {"id": "abcd4", "comp": "Fe=0.25+Ni=0.25+Cr=0.25+Al=0.25", "feat": 2.5, "y": 248.0},
                {"id": "abcd4b", "comp": "Fe=0.40+Ni=0.20+Cr=0.20+Al=0.20", "feat": 2.2, "y": 226.0},
            ]
            cand_rows = [
                {"id": "cand_ok", "comp": "Fe=0.2+Ni=0.3+Cr=0.2+Al=0.3", "feat": 2.6},
                {"id": "cand_unident", "comp": "Fe=0.5+Mo=0.5", "feat": 2.0},
            ]
            with meas_p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["id", "comp", "feat", "y"])
                w.writeheader()
                w.writerows(meas_rows)
            with cand_p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["id", "comp", "feat"])
                w.writeheader()
                w.writerows(cand_rows)

            proc = subprocess.run(
                [sys.executable, "-B", str(stat_script), "--measured", str(meas_p), "--candidates", str(cand_p), "--components-col", "comp", "--target", "y", "--out", str(out_d)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summ = json.loads((out_d / "summary.json").read_text(encoding="utf-8"))
            loo_gp = summ["cv"]["loo"]["joint_anova2_gp"]
            self.assertIn("mean_signed_error", loo_gp)
            self.assertIn("calibration_slope", loo_gp)
            self.assertIn("calibration_intercept", loo_gp)
            # Constant multi_order_extrap mean baseline omits unstable calibration slope
            self.assertIn("mean_signed_error", summ["cv"]["loo"]["mean_baseline"])
            self.assertNotIn("calibration_slope", summ["cv"]["multi_order_extrap"]["mean_baseline"])
            # Sibling by_order stratification covers order_0..order_4 and order_3plus
            by_ord = summ["cv"]["by_order"]
            for ok in ("order_0", "order_1", "order_2", "order_3", "order_4", "order_3plus"):
                self.assertIn(ok, by_ord)
            # Unique-observation LGO deduplicates multi-group test rows
            self.assertIn("leave_group_out_unique_obs", summ["cv"])
            self.assertLessEqual(
                summ["cv"]["leave_group_out_unique_obs"]["joint_anova2_gp"]["n"],
                summ["n_measured"],
            )
            self.assertEqual(summ["identifiability"]["n_identifiable_candidates"], 1)

            # Duplicate candidate IDs rejected cleanly
            cand_dup = root / "cand_dup.csv"
            with cand_dup.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["id", "comp", "feat"])
                w.writeheader()
                w.writerows([cand_rows[0], cand_rows[0]])
            p_dup = subprocess.run(
                [sys.executable, "-B", str(stat_script), "--measured", str(meas_p), "--candidates", str(cand_dup), "--components-col", "comp", "--target", "y", "--out", str(root / "out_dup")],
                capture_output=True, text=True,
            )
            self.assertNotEqual(p_dup.returncode, 0)
            self.assertIn("duplicate identifier", p_dup.stderr)

        # Verify bio_physics_energy.py metal guard & tight_shell_warning & energies_csv_columns
        pe_src = (HROOT / "gx_libs" / "methods" / "bio" / "bio_physics_energy.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(pe_src.count("is_metal()"), 2)
        self.assertGreaterEqual(pe_src.count('"tight_shell_warning"'), 2)
        self.assertGreaterEqual(pe_src.count('"energies_csv_columns"'), 2)


if __name__ == "__main__":
    unittest.main()
