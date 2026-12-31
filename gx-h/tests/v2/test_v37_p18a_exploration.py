"""GX v3.7 P1.8a acceptance tests: immutable CoW checkpoints, 4-branch zero-clobber isolation, warm resume/fork, Arbor exploration tree & R15 reopen."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import tokenize
import unittest

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core.errors import ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from gx_core.v3.catalog import v3_limits_provider
from gx_core.v3.cli import _format_continue_context, continue_v3_run, open_v3_workspace
from gx_core.v3.mcp_server import _parse_codex_session_id, build_codex_exec_cmd
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _mk_session(root: Path, *, load_installed: bool = False) -> tuple[ResearchSession, object]:
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    artifacts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    budgets.init_budget("b1", {
        "job_submissions": 500, "cpu_seconds": 3_600_000, "gpu_jobs": 50,
        "gpu_minutes": 10_000, "gpu_seconds": 600_000, "wall_seconds": 3_600_000, "memory_mib": 1_000_000,
    })
    store.create_run("proj:p18a", run_id="run_p18a", pins={})
    engine = ComputeEngine(store, artifacts, budgets, jobs_root=root / "jobs", limits_provider=v3_limits_provider)
    sess = ResearchSession(
        store, artifacts, budgets, engine,
        run_id="run_p18a", work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestV37P18aExploration(unittest.TestCase):
    def test_01_four_parallel_dirty_branches_zero_clobber_and_backtrack_fork(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p18a_br_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            try:
                # Start from a dirty workspace containing an untracked script + shared immutable data/
                (sess.work_dir / "data").mkdir(exist_ok=True)
                (sess.work_dir / "data" / "dataset.csv").write_text("x,y\n1,2\n2,4\n", encoding="utf-8")
                (sess.work_dir / "fit.py").write_text("VERSION = 'base_dirty'\n", encoding="utf-8")
                (sess.work_dir / "untracked_helper.py").write_text("OFFSET = 10\n", encoding="utf-8")

                barrier = threading.Barrier(4, timeout=10.0)
                seen_cwds: dict[str, str] = {}

                def _branch_runner(child_id: str, question: str, info: dict) -> dict:
                    wd = Path(str(info["work_dir"]))
                    seen_cwds[child_id] = str(wd)
                    # Every branch sees the dirty untracked files & read-only data symlink
                    self.assertTrue((wd / "fit.py").is_file())
                    self.assertTrue((wd / "untracked_helper.py").is_file())
                    self.assertTrue((wd / "data" / "dataset.csv").is_file())
                    self.assertTrue((wd / "data").is_symlink())
                    idx = int(question.split("#", 1)[1])
                    barrier.wait()
                    # All 4 branches concurrently overwrite the EXACT SAME relative filenames!
                    (wd / "fit.py").write_text(f"VERSION = 'branch_{idx}'\nSCORE = {0.5 + 0.1 * idx:.2f}\n", encoding="utf-8")
                    (wd / "out" / "metrics.json").write_text(json.dumps({"branch": idx, "score": round(0.5 + 0.1 * idx, 2)}), encoding="utf-8")
                    time.sleep(0.03)
                    # Verify zero cross-branch clobbering after concurrent writes
                    self.assertIn(f"branch_{idx}", (wd / "fit.py").read_text(encoding="utf-8"))
                    return {"returncode": 0, "output_tail": f"branch {idx} ok", "codex_thread_id": f"01a2cd00-0000-7000-8000-00000000000{idx}"}

                sess.set_child_runner(_branch_runner)
                # Launch 4 parallel background branches from one dirty snapshot
                r1 = sess.gx_delegate("Explore hypothesis #1", base=".", background=True)
                cp_shared = r1["base_checkpoint"]
                self.assertTrue(str(cp_shared).startswith("cp_"))
                r2 = sess.gx_delegate("Explore hypothesis #2", base=cp_shared, background=True)
                r3 = sess.gx_delegate("Explore hypothesis #3", base=cp_shared, background=True)
                r4 = sess.gx_delegate("Explore hypothesis #4", base=cp_shared, background=True)
                for th in list(sess._bg_threads.values()):
                    th.join(timeout=10.0)

                # Original Lead dirty workspace is 100% untouched (zero git init, zero file clobbering)
                self.assertFalse((sess.work_dir / ".git").exists())
                self.assertEqual((sess.work_dir / "fit.py").read_text(encoding="utf-8"), "VERSION = 'base_dirty'\n")
                self.assertEqual(len(set(seen_cwds.values())), 4)

                # gx_find(kind="branches") exposes exit checkpoints & codex_thread_ids
                b_list = sess.gx_find(kind="branches")
                by_sid = {b["seat_id"]: b for b in b_list["branches"]}
                self.assertIn(r2["seat_id"], by_sid)
                b2_exit_cp = by_sid[r2["seat_id"]].get("exit_checkpoint")
                self.assertIsNotNone(b2_exit_cp, by_sid[r2["seat_id"]])
                self.assertEqual(by_sid[r2["seat_id"]].get("codex_thread_id"), "01a2cd00-0000-7000-8000-000000000002")

                # Fork Branch 5 directly from Branch 2's exit implementation (both by checkpoint ID AND by seat_id)!
                captured_b5: dict[str, str] = {}
                def _verify_fork(child_id: str, question: str, info: dict) -> dict:
                    wd = Path(str(info["work_dir"]))
                    captured_b5["fit"] = (wd / "fit.py").read_text(encoding="utf-8")
                    captured_b5["metrics"] = (wd / "out" / "metrics.json").read_text(encoding="utf-8")
                    captured_b5["session_mode"] = str(info.get("session_mode") or "")
                    captured_b5["target_thread_id"] = str(info.get("target_thread_id") or "")
                    return {"returncode": 0, "output_tail": "fork ok"}

                sess.set_child_runner(_verify_fork)
                r5 = sess.gx_delegate("Pivot from Branch 2", base=r2["seat_id"], session=f"fork:{r2['seat_id']}")
                self.assertIn("branch_2", captured_b5["fit"])
                self.assertIn('"branch": 2', captured_b5["metrics"])
                self.assertEqual(captured_b5["session_mode"], "fork")
                self.assertEqual(captured_b5["target_thread_id"], "01a2cd00-0000-7000-8000-000000000002")
                self.assertEqual(r5["base_checkpoint"], b2_exit_cp)

                # Blind seat MUST NEVER use base/session or resume/fork!
                with self.assertRaises(ScopeDenied):
                    sess.gx_delegate("Blind with base", blind=True, base=".")
                with self.assertRaises(ScopeDenied):
                    sess.gx_delegate("Blind with session", blind=True, session=f"fork:{r2['seat_id']}")
            finally:
                sess.close()
                store.close()

    def test_02_codex_resume_fork_cmd_and_warm_agent_loop_replies(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p18a_ses_") as td:
            root = Path(td)
            # 1. Verify build_codex_exec_cmd drops --ephemeral ONLY for non-blind seats & formats resume/fork without -C
            cmd_blind, _ = build_codex_exec_cmd(
                codex_bin="/usr/bin/codex", workspace=root, run_id="r1", seat_id="bl1",
                cwd=root / "b", model="gpt-6.3-astra", effort="high", blind=True,
            )
            self.assertIn("--ephemeral", cmd_blind)
            self.assertIn("--sandbox", cmd_blind)

            cmd_norm, _ = build_codex_exec_cmd(
                codex_bin="/usr/bin/codex", workspace=root, run_id="r1", seat_id="s1",
                cwd=root / "w", model="gpt-6.3-astra", effort="high", blind=False, work_dir_override=root / "w",
            )
            self.assertNotIn("--ephemeral", cmd_norm)
            self.assertIn("--work-dir", " ".join(cmd_norm))

            cmd_res, _ = build_codex_exec_cmd(
                codex_bin="/usr/bin/codex", workspace=root, run_id="r1", seat_id="s1",
                cwd=root / "w", model="gpt-6.3-astra", effort="high", blind=False,
                session_mode="resume", target_session_id="01a2cd65-dff3-7b53-ad9d-b33cc0c3a7b6",
            )
            self.assertEqual(cmd_res[3:7], ["exec", "-C", str((root / "w").resolve()), "resume"])
            self.assertEqual(cmd_res[-2:], ["01a2cd65-dff3-7b53-ad9d-b33cc0c3a7b6", "-"])
            self.assertEqual(_parse_codex_session_id("", "session id: 01a2cd65-dff3-7b53-ad9d-b33cc0c3a7b6\n"), "01a2cd65-dff3-7b53-ad9d-b33cc0c3a7b6")
            self.assertEqual(_parse_codex_session_id('{"type":"thread.started","thread_id":"01a2cd65-1111-7b53-ad9d-b33cc0c3a7b6"}\n', ""), "01a2cd65-1111-7b53-ad9d-b33cc0c3a7b6")

            # Verify blind CODEX_HOME strips sessions/ history while keeping auth.json only
            from gx_core.v3.mcp_server import _prepare_blind_codex_home
            src_ch = root / "src_codex"
            (src_ch / "sessions").mkdir(parents=True)
            (src_ch / "auth.json").write_text('{"token":"ok"}', encoding="utf-8")
            (src_ch / "sessions" / "secret.jsonl").write_text("SECRET_NONBLIND_THREAD\n", encoding="utf-8")
            blind_ch = _prepare_blind_codex_home(root / "blind_seat", src_ch)
            self.assertTrue((blind_ch / "auth.json").is_file())
            self.assertFalse((blind_ch / "sessions").exists())

            # 2. Verify warm module resume in ResearchAgentLoop preserves prior turns AND fold() retains prior replies!
            sess, store = _mk_session(root)
            try:
                seen_msg_counts: list[int] = []
                def _fake_llm(msgs, tools, *, seat_id):
                    seen_msg_counts.append(len(msgs))
                    if seat_id == "lit_mod":
                        return {
                            "content": "",
                            "tool_calls": [{"id": f"tc_{len(seen_msg_counts)}", "name": "gx_send", "arguments": {"to": "lead", "text": f"reply_round_{len(seen_msg_counts)}"}}],
                        } if len(msgs) <= 4 or msgs[-1].get("role") == "user" else {"content": "done", "tool_calls": []}
                    return {"content": "lead done", "tool_calls": []}

                loop = ResearchAgentLoop(sess, _fake_llm)
                sess.gx_delegate("Round 1 lit check", kind="module", module_id="lit_mod")
                first_turn_len = seen_msg_counts[0]
                sess.gx_delegate("Round 2 follow-up", kind="module", module_id="lit_mod", session="resume")
                # Resumed turn starts with prior dialogue preserved (> first_turn_len)!
                self.assertGreater(seen_msg_counts[2], first_turn_len)
                board = sess.gx_find(kind="board")["board"]
                self.assertGreaterEqual(len(board["subagents"]["lit_mod"]["replies"]), 2)
            finally:
                sess.close()
                store.close()

    def test_03_arbor_exploration_tree_r15_reopen_split_compare_and_continue_brief(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p18a_tree_") as td:
            root = Path(td)
            ws = root / "ws"
            f_bad = root / "batch1.csv"
            f_good = root / "batch2.csv"
            f_bad.write_text("id,v\n1,10\n", encoding="utf-8")
            f_good.write_text("id,v\n1,5\n", encoding="utf-8")
            s1, r1, cinfo1 = continue_v3_run(ws, data_files=[f_bad, f_good])
            try:
                ref_bad = cinfo1["ingested_data"][0]["ref"]
                ref_good = cinfo1["ingested_data"][1]["ref"]
                # Propose tree: H_root -> H_lead (supported by batch1), H_parked (supported by batch2), H_dead (pruned)
                s1.gx_send("board", "Root question", hypothesis_id="H_root", relation="propose")
                s1.gx_send("board", "Leading model", hypothesis_id="H_lead", relation="leading", refs=[ref_bad], observation={"observation_id": "o_lead", "parent": "H_root", "supports": ["H_lead"], "metric": "rho", "value": 0.86, "split": "dev", "checkpoint": "cp_lead"})
                s1.gx_send("board", "Parked rival", hypothesis_id="H_parked", relation="parked", refs=[ref_good], observation={"observation_id": "o_park_dev", "parent": "H_root", "supports": ["H_parked"], "metric": "rho", "value": 0.78, "split": "dev", "checkpoint": "cp_park"})
                s1.gx_send("board", "Parked heldout", hypothesis_id="H_parked", relation="supports", refs=[ref_good], observation={"observation_id": "o_park_ho", "metric": "rho", "value": 0.81, "split": "heldout", "checkpoint": "cp_park"})
                s1.gx_send("board", "Single-rotamer GBSA blows up on clashes", hypothesis_id="H_dead", relation="prune", observation={"parent": "H_root", "failure_kind": "scientific_negative", "lesson": "single-rotamer GBSA fails on steric clashes"})
                s1.gx_send("board", "Key insight from batch2", hypothesis_id="H_parked", relation="insight", refs=[ref_good], observation={"propagate_to": "root", "insight": "protonation state of His57 dominates interface ddG"})
                s1.gx_send("board", "Poisoned batch1 lesson", hypothesis_id="H_lead", relation="insight", refs=[ref_bad], observation={"propagate_to": "root", "insight": "POISONED_BATCH1_LESSON"})
                s1.gx_send("board", "Unrelated branch", hypothesis_id="H_other_parent", relation="parked", refs=[ref_good], observation={"observation_id": "o_other", "parent": "H_other_root", "supports": ["H_other_parent"]})

                # Retract batch1 -> H_lead collapses -> ONLY sibling H_parked becomes reopen_candidate (NOT unrelated H_other_parent), and poisoned lesson vanishes!
                s1.gx_send("board", "Retract contaminated batch1", retract_ref=ref_bad, retract_reason="batch_drift")

                frontier = s1.gx_find(kind="board", query="frontier")["board"]
                self.assertEqual(frontier["schema"], "gx.v3.board_frontier/1")
                self.assertIn("H_parked", frontier["reopen_candidates"])
                self.assertNotIn("H_other_parent", frontier["reopen_candidates"])
                self.assertTrue(any(d["hypothesis_id"] == "H_dead" and d["failure_kind"] == "scientific_negative" for d in frontier["dead_ends"]))
                self.assertTrue(any("His57" in ins["text"] for ins in frontier["propagated_insights"]))
                self.assertNotIn("POISONED_BATCH1_LESSON", json.dumps(frontier, ensure_ascii=False))

                # Compare view keeps dev vs heldout (and issues) strictly separate
                cmp_v = s1.gx_find(kind="board", query="compare")["board"]
                splits = {(g["issue"], g["metric"], g["split"]) for g in cmp_v["comparison_groups"]}
                self.assertIn(("default", "rho", "dev"), splits)
                self.assertIn(("default", "rho", "heldout"), splits)

                # Priority-ordered <=500 B continue brief puts most recent hypotheses first, excludes poisoned lessons!
                for i in range(15):
                    s1.gx_send("board", f"Old hyp {i}", hypothesis_id=f"A_old_{i:02d}", relation="propose")
                s1.gx_send("board", "Latest breakthrough", hypothesis_id="Z_latest_breakthrough", relation="leading")
                ctx = _format_continue_context(s1, cinfo1)
                self.assertIn("Z_latest_breakthrough", ctx)
                self.assertIn("reopen_candidates=H_parked", ctx)
                self.assertIn("His57", ctx)
                self.assertNotIn("POISONED_BATCH1_LESSON", ctx)
                brief_line = next(ln for ln in ctx.splitlines() if ln.startswith("Prior Ledger Context:"))
                self.assertLessEqual(len((brief_line + "\n").encode("utf-8")), 500)

                # Literature shorthands s2: and arxiv-q: resolve cleanly via general.json
                self.assertIn("api.semanticscholar.org/graph/v1/paper/search", s1._resolve_fetch_url("s2:serine protease ddG"))
                self.assertIn("export.arxiv.org/api/query", s1._resolve_fetch_url("arxiv-q:hypothesis tree"))
            finally:
                s1.close()
                s1.store.close()

    def test_04_p18a_red_lines_schema_bytes_and_semis(self) -> None:
        self.assertIn("gx_delegate(base=", SYSTEM_PROMPT_LEAD)
        lead = resident_tool_schemas(blind=False)
        blind = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead), 7)
        self.assertEqual(len(blind), 3)
        lead_bytes = len(json.dumps(lead, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(lead_bytes, 2800, f"RESIDENT_TOOLS exceeded 2800 B: {lead_bytes}")
        v3_dir = _GX_H / "gx_core" / "v3"
        semis = []
        for p in sorted(v3_dir.glob("*.py")):
            with p.open("rb") as fh:
                semis.extend(f"{p.name}:{tok.start[0]}" for tok in tokenize.tokenize(fh.readline) if tok.type == tokenize.OP and tok.string == ";")
        self.assertEqual(semis, [])


    def test_05_continue_materializes_valid_ancestors_excludes_retracted_and_keeps_r15(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p18a_anc_") as td:
            root = Path(td)
            ws = root / "ws"
            fa, fb, fc = root / "batch_a.csv", root / "batch_b.csv", root / "wave2_c.csv"
            fa.write_text("id,v\n1,10\n", encoding="utf-8")
            fb.write_text("id,v\n1,20\n", encoding="utf-8")
            fc.write_text("id,v\n1,30\n", encoding="utf-8")
            s1, r1, _ = continue_v3_run(ws, data_files=[fa, fb])
            try:
                (s1.work_dir / "out" / "w1.json").write_text('{"ok": true}', encoding="utf-8")
                # Retract batch_a before Wave 2, publish clean report on batch_b
                s1.gx_send("board", "Retract batch_a", retract_ref="batch_a.csv", retract_reason="qc_fail")
                p1 = s1.gx_publish("Wave 1 report body.", refs=["out/w1.json"], verdict="SUPPORTED", final=True)
                self.assertTrue(p1["sealed"], p1)
            finally:
                s1.close()
                s1.store.close()

            s2, _r2, c2 = continue_v3_run(ws, from_run_id=r1, data_files=[fc])
            try:
                # Valid ancestor batch_b.csv & parent_report.md are immediately available locally in cwd; retracted batch_a.csv is NOT!
                self.assertTrue((s2.work_dir / "data" / "batch_b.csv").is_file())
                self.assertTrue((s2.work_dir / "data" / "wave2_c.csv").is_file())
                self.assertFalse((s2.work_dir / "data" / "batch_a.csv").exists())
                self.assertTrue((s2.work_dir / "prior_data" / "parent_report.md").is_file())
                self.assertIn("Wave 1 report body.", (s2.work_dir / "prior_data" / "parent_report.md").read_text(encoding="utf-8"))
                self.assertEqual(c2.get("parent_report_path"), "prior_data/parent_report.md")
                ctx = _format_continue_context(s2, c2)
                self.assertIn("prior_data/parent_report.md", ctx)

                # Consuming materialized local data/batch_b.csv via gx_exec preserves exact ancestor R15 lineage!
                rex = s2.gx_exec(
                    "python3 -c 'import json; open(\"out/from_b.json\",\"w\").write(json.dumps({\"ok\":1}))'",
                    inputs={"from_b.json": ["data/batch_b.csv"]},
                )
                b_out_ref = rex["sealed_outputs"][0]["ref"]
                blk = s2.gx_publish(
                    "Try claiming on newly retracted batch_b",
                    refs=[b_out_ref],
                    retractions=["batch_b.csv"],
                    verdict="SUPPORTED",
                )
                self.assertFalse(blk["sealed"], blk)
                self.assertTrue(any(b.get("code") == "cited_ref_retracted" for b in blk["blockers"]), blk)
            finally:
                s2.close()
                s2.store.close()

            # Resuming ACTIVE child run AFTER batch_b was retracted MUST clean up materialized data/batch_b.csv!
            s2_res, _, _ = continue_v3_run(ws, from_run_id=r1)
            try:
                self.assertFalse((s2_res.work_dir / "data" / "batch_b.csv").exists())
                self.assertTrue((s2_res.work_dir / "data" / "wave2_c.csv").is_file())
            finally:
                s2_res.close()
                s2_res.store.close()


if __name__ == "__main__":
    unittest.main()
