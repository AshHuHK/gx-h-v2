"""Comprehensive regression suite for GX v3.6 P1a.

Verifies:
  1. F1-F8 evidence, unit, filter, seat-generation, cache-key, replay & external-origin R15 closures.
  2. Portable EGFR replay: relative input & `Path("out/...")` capture, selective R15 retraction
     (retracting 6LUD cascades contacts/panel/combined/blind-review/report while independent Material B stays VALID),
     bounded inline snapshot limits, and `gx.dataset_manifest/1` validation.
  3. Four-surface Discovery Triad (<=384 B 5-line snapshot never in blind, compact gx_find + legacy quarantine,
     gx_fetch compatible_methods, fold_board_delta notes/reviews/subagents) + thin domain hooks (previewers & argv_prefix).
  4. Zero implicit shell kills (`gx_exec` MCP slice + wait/cancel handles + explicit timeout_seconds) & P1a core invariants.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core.errors import IdempotencyConflict, SchemaInvalid
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop
from gx_core.v3.catalog import (
    MethodSpec,
    UnifiedCatalog,
    build_ambient_station_snapshot,
    load_python_script_spec,
    validate_dataset_manifest,
)
from gx_core.v3.evidence import (
    fold,
    fold_board_delta,
    fold_with_provenance,
    resolve_retraction,
    run_post_filter,
)
from gx_core.v3.materials import _unique_headers, load_rows_from_material, preview_material
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _mk_session(
    root: Path,
    *,
    load_installed: bool = False,
    fetch_map: dict[str, tuple[bytes, str]] | None = None,
) -> tuple[ResearchSession, Any]:
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    with store.tx():
        budgets.init_budget("default", {
            "job_submissions": 200, "cpu_seconds": 36000, "gpu_jobs": 50,
            "gpu_minutes": 1000, "gpu_seconds": 60000, "wall_seconds": 36000, "memory_mib": 1_000_000,
        })
        rid = store.create_run("p1a-test")["run_id"]
    eng = ComputeEngine(store, arts, budgets, root / "jobs")
    fmap = fetch_map or {}

    def _fetch(url: str) -> tuple[bytes, str]:
        if url in fmap:
            return fmap[url]
        raise RuntimeError(f"unexpected fetch: {url}")

    sess = ResearchSession(
        store, arts, budgets, eng,
        run_id=rid, work_dir=root / "work", budget_ref="default",
        load_installed_catalog=load_installed,
        fetch_transport=_fetch if fetch_map is not None else None,
    )
    return sess, store


class TestGXv36P1a(unittest.TestCase):
    def test_01_f1_to_f8_evidence_and_cache_soundness(self) -> None:
        # F1: unit-normalized prediction_divergences (1 uM == 1000 nM -> 0 spread; incompatible nM vs nm skipped)
        evs_f1 = [
            {"event_id": 1, "ts": 1, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H1", "prediction": {"metric": "kd", "threshold": 1.0, "direction": "le", "unit": "uM"}}},
            {"event_id": 2, "ts": 2, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H2", "prediction": {"metric": "kd", "threshold": 1000.0, "direction": "le", "unit": "nM"}}},
            {"event_id": 3, "ts": 3, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H3", "prediction": {"metric": "dist", "threshold": 10.0, "direction": "le", "unit": "nM"}}},
            {"event_id": 4, "ts": 4, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H4", "prediction": {"metric": "dist", "threshold": 10.0, "direction": "le", "unit": "nm"}}},
        ]
        b1 = fold(evs_f1, primary_run_id="r1")
        self.assertEqual(b1["prediction_divergences"], [], "1 uM vs 1000 nM and incompatible nM vs nm must not fabricate divergences")

        evs_f1_real = [
            evs_f1[0],
            {"event_id": 2, "ts": 2, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H2", "prediction": {"metric": "kd", "threshold": 5000.0, "direction": "le", "unit": "nM"}}},
        ]
        b1r = fold(evs_f1_real, primary_run_id="r1")
        self.assertEqual(len(b1r["prediction_divergences"]), 1)
        self.assertAlmostEqual(b1r["prediction_divergences"][0]["spread"], 4.0, places=4)

        # F2: missing unit or missing/qualitative direction abstains (never manufactures refutation!)
        evs_f2 = [
            {"event_id": 1, "ts": 1, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H_unit", "prediction": {"metric": "kd", "threshold": 10.0, "direction": "le", "unit": "nM"}}},
            {"event_id": 2, "ts": 2, "run_id": "r1", "kind": "hypothesis.noted", "payload": {"issue": "i1", "id": "H_dir", "prediction": {"metric": "score", "threshold": 5.0, "direction": ""}}},
            {"event_id": 3, "ts": 3, "run_id": "r1", "kind": "observation.recorded", "payload": {"issue": "i1", "observation_id": "o1", "hypothesis_ids": ["H_unit"], "metric": "kd", "value": 999.0}},
            {"event_id": 4, "ts": 4, "run_id": "r1", "kind": "observation.recorded", "payload": {"issue": "i1", "observation_id": "o2", "hypothesis_ids": ["H_dir"], "metric": "score", "value": 999.0}},
        ]
        b2 = fold(evs_f2, primary_run_id="r1")
        self.assertEqual(b2["issues"]["i1"]["hypotheses"]["H_unit"]["refuting_obs"], [])
        self.assertEqual(b2["issues"]["i1"]["hypotheses"]["H_dir"]["refuting_obs"], [])

        # F3: globally unique headers even when preexisting `__2` exists (zero collision/overwrite)
        uniq = _unique_headers(["x", "x", "x__2"])
        self.assertEqual(len(set(uniq)), 3)
        self.assertEqual(uniq, ["x", "x__2", "x__2__2"])
        with tempfile.TemporaryDirectory(prefix="gx_p1a_f3_") as td:
            csv_p = Path(td) / "dup.csv"
            csv_p.write_text("x,x,x__2\n1,2,3\n", encoding="utf-8")
            rows = load_rows_from_material(csv_p)
            self.assertEqual(rows, [{"x": "1", "x__2": "2", "x__2__2": "3"}])

        # F4: post_filter splits missing_ids (None/""/NaN) vs invalid_ids (bool/malformed/±inf)
        pf = run_post_filter(
            [
                {"id": "ok", "v": -2.0},
                {"id": "null_v", "v": None},
                {"id": "empty_v", "v": ""},
                {"id": "nan_v", "v": "nan"},
                {"id": "bool_v", "v": True},
                {"id": "bad_txt", "v": "N/A"},
                {"id": "inf_v", "v": float("inf")},
            ],
            criteria_version="v1", metric="v", threshold=-1.0, direction="le", missing_rule="include",
        )
        self.assertEqual(pf["missing_ids"], ["null_v", "empty_v", "nan_v"])
        self.assertEqual(pf["invalid_ids"], ["bool_v", "bad_txt", "inf_v"])
        self.assertEqual(pf["passed_ids"], ["ok", "null_v", "empty_v", "nan_v"])
        for bad_id in ("bool_v", "bad_txt", "inf_v"):
            self.assertNotIn(bad_id, pf["passed_ids"])

        # F5: reopened seat generation scoping isolates old replies
        evs_f5 = [
            {"event_id": 1, "ts": 1, "run_id": "r1", "kind": "module.opened", "payload": {"module_id": "rev", "seat_id": "rev", "blind": True, "question": "gen1"}},
            {"event_id": 2, "ts": 2, "run_id": "r1", "kind": "message.sent", "actor": "rev", "payload": {"from": "rev", "to": "lead", "text": "old gen1 reply", "opened_event_id": 1}},
            {"event_id": 3, "ts": 3, "run_id": "r1", "kind": "module.opened", "payload": {"module_id": "rev", "seat_id": "rev", "blind": True, "question": "gen2"}},
            {"event_id": 4, "ts": 4, "run_id": "r1", "kind": "message.sent", "actor": "rev", "payload": {"from": "rev", "to": "lead", "text": "late gen1 reply", "opened_event_id": 1}},
            {"event_id": 5, "ts": 5, "run_id": "r1", "kind": "message.sent", "actor": "rev", "payload": {"from": "rev", "to": "lead", "text": "fresh gen2 reply", "opened_event_id": 3}},
        ]
        b5 = fold(evs_f5, primary_run_id="r1")
        rep_texts = [r["text"] for r in b5["subagents"]["rev"]["replies"]]
        self.assertEqual(rep_texts, ["fresh gen2 reply"])

        # F8 part 1: row-level parents AND common parents both traverse!
        st_f8, reasons_f8 = resolve_retraction(
            [{"origin_run": "r1", "ref": "tbl", "row_id": "row1"}],
            retracted_sources=set(),
            retracted_refs={("r1", "common_parent")},
            derived_parents={("r1", "tbl"): [{"origin_run": "r1", "ref": "common_parent"}]},
            derived_row_parents={("r1", "tbl", "row1"): [{"origin_run": "r1", "ref": "valid_row_src"}]},
        )
        self.assertEqual(st_f8, "RETRACTED")
        self.assertIn("r1::common_parent", reasons_f8)

        # F6 + F7 + F8 part 2: cross-project global cache reuse + external retraction propagating into local fold() & publish()
        with tempfile.TemporaryDirectory(prefix="gx_p1a_f678_") as td:
            root = Path(td)
            gcache = root / "gcache"
            with mock.patch.dict(os.environ, {"GX_GLOBAL_CACHE": str(gcache)}):
                sess_a, store_a = _mk_session(root / "proj_a")
                sess_b, store_b = _mk_session(root / "proj_b")
                try:
                    script_src = (
                        "import json, os, sys\n"
                        "from pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'det-echo@1', 'reusable': True, 'inputs': ['data'], 'outputs': ['out.json'], "
                        "'args': ['--data', '{in.data}', '--out', '{out.dir}']}\n"
                        "args = sys.argv[1:]\n"
                        "d = Path(args[args.index('--data') + 1]).read_text().strip()\n"
                        "out = Path(args[args.index('--out') + 1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'out.json').write_text(json.dumps({'echo': d}))\n"
                    )
                    (sess_a.work_dir / "echo.py").write_text(script_src, encoding="utf-8")
                    (sess_b.work_dir / "echo.py").write_text(script_src, encoding="utf-8")
                    src_a = sess_a.artifacts.seal(sess_a.run_id, b"same-payload", media_type="text/plain", object_type="gx.fetched/1", origin_ref="fetch:A")
                    with store_a.tx():
                        store_a.append(sess_a.run_id, "source.acquired", "lead", {"origin_run": sess_a.run_id, "source_id": "srcA", "ref": src_a.ref, "sha256": src_a.sha256}, subject_id=src_a.ref)
                    ra = sess_a.gx_run("echo.py", inputs=[{"role": "data", "ref": src_a.ref}], ops={"reuse": True})
                    self.assertEqual(ra["status"], "SUCCEEDED")

                    # Project B has TWO distinct refs with identical bytes (F6!)
                    src_b1 = sess_b.artifacts.seal(sess_b.run_id, b"same-payload", media_type="text/plain", object_type="gx.fetched/1", origin_ref="fetch:B1")
                    src_b2 = sess_b.artifacts.seal(sess_b.run_id, b"same-payload", media_type="text/plain", object_type="gx.fetched/1", origin_ref="fetch:B2")
                    rb1 = sess_b.gx_run("echo.py", inputs=[{"role": "data", "ref": src_b1.ref}], ops={"reuse": True}, op_id="op_reuse_1")
                    self.assertTrue(rb1.get("reused_from_global_cache"))
                    # F6: reusing same op_id with distinct source ref src_b2 (same SHA!) MUST raise IdempotencyConflict!
                    with self.assertRaises(IdempotencyConflict):
                        sess_b.gx_run("echo.py", inputs=[{"role": "data", "ref": src_b2.ref}], ops={"reuse": True}, op_id="op_reuse_1")

                    reused_ref = rb1["outputs"]["out.json"]
                    sess_b.gx_send("board", "Supports H1 via cached echo", refs=[reused_ref], relation="supports", hypothesis_id="H1", observation={"observation_id": "obs_ext", "output_ref": reused_ref, "supports": ["H1"]})
                    brd_before = fold_with_provenance(store_b, sess_b.artifacts, sess_b.run_id)
                    self.assertEqual(brd_before["issues"]["default"]["observations"]["obs_ext"]["retraction_status"], "VALID")

                    # Now RETRACT src_a in Project A!
                    with store_a.tx():
                        store_a.append(sess_a.run_id, "source.retracted", "pi", {"origin_run": sess_a.run_id, "source_id": "srcA", "ref": src_a.ref, "reason": "upstream_err"})

                    # F8: Project B local fold() AND gx_publish() immediately see external retraction!
                    brd_after = fold_with_provenance(store_b, sess_b.artifacts, sess_b.run_id)
                    self.assertEqual(brd_after["issues"]["default"]["observations"]["obs_ext"]["retraction_status"], "RETRACTED")
                    pub_blocked = sess_b.gx_publish("Trying to claim H1", refs=[reused_ref], verdict="SUPPORTED", claims=["H1"])
                    self.assertFalse(pub_blocked["sealed"])
                    codes = {b["code"] for b in pub_blocked["blockers"]}
                    self.assertTrue({"cited_ref_retracted", "no_valid_supporting_evidence"} & codes)

                    # F7: replaying op_reuse_1 after retraction MUST NOT return stale cached reuse response!
                    rb_replay = sess_b.gx_run("echo.py", inputs=[{"role": "data", "ref": src_b1.ref}], ops={"reuse": True}, op_id="op_reuse_1")
                    self.assertFalse(rb_replay.get("reused_from_global_cache", False))
                    self.assertEqual(rb_replay["status"], "SUCCEEDED")
                finally:
                    sess_a.close(); store_a.close(); sess_b.close(); store_b.close()

    def test_02_portable_egfr_replay_selective_r15_and_dataset_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p1a_egfr_") as td:
            root = Path(td)
            fmap = {
                "https://files.rcsb.org/download/IRE.cif": (b"data_IRE\n_chem_comp.id IRE\n", "chemical/x-cif"),
                "https://files.rcsb.org/download/6LUD.pdb": (b"ATOM      1  CA  MET A 790       1.0   2.0   3.0\n", "chemical/x-pdb"),
                "https://example.org/mat_b.csv": (b"id,val\nb1,42\n", "text/csv"),
            }
            sess, store = _mk_session(root, fetch_map=fmap)
            try:
                f_ire = sess.gx_fetch("https://files.rcsb.org/download/IRE.cif", output="IRE.cif")
                f_6lud = sess.gx_fetch("https://files.rcsb.org/download/6LUD.pdb", output="6LUD.pdb")
                f_b = sess.gx_fetch("https://example.org/mat_b.csv", output="mat_b.csv")

                # Plain script reading relative IRE.cif & 6LUD.pdb and writing relative Path("out/...")
                (sess.work_dir / "audit.py").write_text(
                    "from pathlib import Path\n"
                    "ire = Path('IRE.cif').read_text()\n"
                    "pdb = Path('6LUD.pdb').read_text()\n"
                    "assert 'IRE' in ire and 'MET A 790' in pdb\n"
                    "out = Path('out'); out.mkdir(exist_ok=True)\n"
                    "(out / 'contacts.csv').write_text('res,dist\\nM790,3.1\\n')\n"
                    "(out / 'egfr_panel.csv').write_text('mut,ddg\\nT790M,2.4\\n')\n",
                    encoding="utf-8",
                )
                r1 = sess.gx_run("audit.py")
                self.assertEqual(r1["status"], "SUCCEEDED", r1)
                self.assertIn("contacts.csv", r1["outputs"])
                self.assertIn("egfr_panel.csv", r1["outputs"])
                panel_ref = r1["outputs"]["egfr_panel.csv"]
                contacts_ref = r1["outputs"]["contacts.csv"]

                # Downstream script with explicit input reads relative egfr_panel.csv and writes Path("out/combined.csv")
                (sess.work_dir / "local_uff.py").write_text(
                    "from pathlib import Path\n"
                    "txt = Path('egfr_panel.csv').read_text()\n"
                    "assert 'T790M' in txt\n"
                    "out = Path('out'); out.mkdir(exist_ok=True)\n"
                    "(out / 'combined.csv').write_text(txt.strip() + '\\nL858R,-0.5\\n')\n",
                    encoding="utf-8",
                )
                r2 = sess.gx_run("local_uff.py", inputs=[{"role": "panel", "ref": panel_ref}])
                self.assertEqual(r2["status"], "SUCCEEDED", r2)
                combined_ref = r2["outputs"]["combined.csv"]

                # Independent Material B scoped explicitly to f_b['ref']
                (sess.work_dir / "calc_b.py").write_text(
                    "from pathlib import Path\n"
                    "txt = Path('mat_b.csv').read_text()\n"
                    "assert 'b1,42' in txt\n"
                    "out = Path('out'); out.mkdir(exist_ok=True)\n"
                    "(out / 'b_summary.csv').write_text('id,score\\nb1,0.99\\n')\n",
                    encoding="utf-8",
                )
                rb = sess.gx_run("calc_b.py", inputs=[{"role": "data", "ref": f_b["ref"]}])
                self.assertEqual(rb["status"], "SUCCEEDED", rb)
                b_sum_ref = rb["outputs"]["b_summary.csv"]

                # Blind reviewer inspects combined_ref and submits review.json
                d_res = sess.gx_delegate("Audit combined EGFR panel", refs=[combined_ref], blind=True)
                seat_id = d_res["seat_id"]
                ex_b = sess.gx_exec("python3 -c \"import json, os; from pathlib import Path; (Path(os.environ['GX_BLIND_OUT'])/'review.json').write_text(json.dumps({'ok': True}))\"", seat_id=seat_id)
                self.assertEqual(ex_b["returncode"], 0, ex_b)
                send_b = sess.gx_send("lead", "Blind review done", seat_id=seat_id)
                blind_sub_ref = send_b["submissions"][0]["ref"]

                # Record observations for BOTH EGFR (H_egfr) and independent Material B (H_b)
                sess.gx_send("board", "EGFR combined supports H_egfr", refs=[combined_ref, blind_sub_ref], relation="supports", hypothesis_id="H_egfr", observation={"observation_id": "obs_egfr", "output_ref": combined_ref, "supports": ["H_egfr"]})
                sess.gx_send("board", "Blind review supports H_egfr", refs=[blind_sub_ref], relation="supports", hypothesis_id="H_egfr", observation={"observation_id": "obs_blind", "output_ref": blind_sub_ref, "supports": ["H_egfr"]})
                sess.gx_send("board", "Material B supports H_b", refs=[b_sum_ref], relation="supports", hypothesis_id="H_b", observation={"observation_id": "obs_b", "output_ref": b_sum_ref, "supports": ["H_b"]})
                pub_ok = sess.gx_publish("Initial EGFR milestone", refs=[contacts_ref, panel_ref, combined_ref, blind_sub_ref], verdict="SUPPORTED", claims=["H_egfr"])
                self.assertTrue(pub_ok["sealed"], pub_ok)
                report_ref = pub_ok["report_ref"]

                # Counterfactual RETRACTION of 6LUD.pdb -> ALL EGFR artifacts + blind review + report retract, while B stays VALID!
                with store.tx():
                    store.append(sess.run_id, "source.retracted", "pi", {"origin_run": sess.run_id, "source_id": f_6lud["source_id"], "ref": f_6lud["ref"], "reason": "counterfactual_6LUD_retract"})
                brd = fold_with_provenance(store, sess.artifacts, sess.run_id)
                obs_map = brd["issues"]["default"]["observations"]
                self.assertEqual(obs_map["obs_egfr"]["retraction_status"], "RETRACTED")
                self.assertEqual(obs_map["obs_blind"]["retraction_status"], "RETRACTED")
                self.assertEqual(obs_map["obs_b"]["retraction_status"], "VALID", "Independent Material B MUST survive 6LUD retraction!")
                # Report citing EGFR also retracts!
                from gx_core.v3.evidence import resolve_validity
                rep_st, _, _ = resolve_validity(store, sess.artifacts, [sess.run_id], [{"origin_run": sess.run_id, "ref": report_ref}])
                self.assertEqual(rep_st, "RETRACTED")
                b_st, _, _ = resolve_validity(store, sess.artifacts, [sess.run_id], [{"origin_run": sess.run_id, "ref": b_sum_ref}])
                self.assertEqual(b_st, "VALID")

                # Bounded snapshot cap rejects oversized sibling cleanly
                with mock.patch("gx_core.v3.session.WS_MAX_FILE_BYTES", 10):
                    with self.assertRaises(SchemaInvalid):
                        sess.gx_run("audit.py")

                # Dataset manifest validation (`gx.dataset_manifest/1`)
                d_dir = root / "big_zarr"
                d_dir.mkdir()
                d_file = d_dir / "shard.bin"
                d_file.write_bytes(b"immutable-shard-v1")
                d_sha = hashlib.sha256(d_file.read_bytes()).hexdigest()
                m_ok = validate_dataset_manifest({
                    "schema": "gx.dataset_manifest/1", "root_uri": f"file://{d_file}",
                    "version": "v1", "content_root": f"sha256:{d_sha}", "verification": "immutable_version",
                })
                self.assertTrue(m_ok["trusted_reusable"])
                m_dir = validate_dataset_manifest({
                    "schema": "gx.dataset_manifest/1", "root_uri": f"file://{d_dir}",
                    "version": "v1", "content_root": "sha256:" + "a" * 64, "verification": "immutable_version",
                })
                self.assertFalse(m_dir["trusted_reusable"])
                m_exp = validate_dataset_manifest({
                    "schema": "gx.dataset_manifest/1", "root_uri": f"file://{d_dir}", "verification": "exploratory",
                })
                self.assertFalse(m_exp["trusted_reusable"])
                with self.assertRaises(SchemaInvalid):
                    validate_dataset_manifest({"schema": "gx.dataset_manifest/1", "root_uri": f"file://{root / 'nonexistent'}"})
            finally:
                sess.close(); store.close()

    def test_03_discovery_triad_board_delta_and_thin_domain_hooks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p1a_disc_") as td:
            root = Path(td)
            fmap = {"https://files.rcsb.org/download/1AO7.pdb": (b"ATOM      1  CA  ALA A   1       0.0   0.0   0.0\n", "chemical/x-pdb")}
            sess, store = _mk_session(root, load_installed=True, fetch_map=fmap)
            try:
                # 1. Boot snapshot: <=384 B, <=5 lines, observational only, NEVER in blind seat!
                snap = build_ambient_station_snapshot(sess.catalog, task="protein structure folding and binding energy")
                self.assertLessEqual(len(snap.encode("utf-8")), 384)
                self.assertLessEqual(len(snap.splitlines()), 5)
                for bad_imp in ("MUST ", "ALWAYS ", "NEVER ", "REQUIRED"):
                    self.assertNotIn(bad_imp, snap.upper())

                seen_sys: dict[str, str] = {}
                def _fake_llm(msgs, tools, *, seat_id):
                    seen_sys[seat_id] = str(msgs[0]["content"])
                    return {"content": "done", "tool_calls": []}

                loop = ResearchAgentLoop(sess, _fake_llm)
                loop.run("test lead boot", max_turns=1)
                self.assertIn("Station ", seen_sys["lead"])
                d_bl = sess.gx_delegate("blind review", blind=True)
                self.assertNotIn("Station ", seen_sys[d_bl["seat_id"]])

                # 2. Compact gx_find() + legacy quarantine + gpu query
                res_def = sess.gx_find()
                self.assertLessEqual(len(res_def["items"]), 6)
                self.assertGreater(res_def.get("legacy_hidden", 0), 100)
                self.assertLessEqual(len(json.dumps(res_def, ensure_ascii=False).encode("utf-8")), 2400)
                res_gpu = sess.gx_find(query="gpu")
                gpu_ids = {it["id"] for it in res_gpu["items"]}
                self.assertIn("bio-physics-energy@1", gpu_ids)
                self.assertIn("bio-fold@1", gpu_ids)
                res_leg = sess.gx_find(query="legacy=true")
                self.assertGreater(len(res_leg["items"]), 6)

                # 3. gx_fetch attaches deduped general compatible_methods once
                f1 = sess.gx_fetch("https://files.rcsb.org/download/1AO7.pdb", output="a.pdb")
                self.assertTrue(1 <= len(f1.get("compatible_methods") or ()) <= 3)
                f2 = sess.gx_fetch("https://files.rcsb.org/download/1AO7.pdb", output="b.pdb")
                self.assertNotIn("compatible_methods", f2)

                # 4. fold_board_delta preserves free-text notes, blind review replies & subagent updates
                before_eid = int(store.conn.execute("SELECT COALESCE(MAX(event_id),0) FROM events WHERE run_id=?", (sess.run_id,)).fetchone()[0])
                sess.gx_send("board", "Competing mechanism note: hydrophobic packing vs electrostatics")
                sess.gx_send("lead", "Blind critique: check ATP Km shift", seat_id=d_bl["seat_id"])
                delta = fold_board_delta(store, sess.artifacts, sess.run_id, since_event_id=before_eid)
                self.assertEqual(len(delta["new_board_notes"]), 1)
                self.assertIn("hydrophobic packing", delta["new_board_notes"][0]["text"])
                self.assertEqual(len(delta["new_review_replies"]), 1)
                self.assertIn("ATP Km shift", delta["new_review_replies"][0]["text"])
                self.assertIn(d_bl["seat_id"], delta["changed_subagents"])

                # 5. Thin domain hooks: declarative previewer + runtime.argv_prefix & env_allowlist
                fake_fits = root / "sample.myext"
                fake_fits.write_bytes(b"CUSTOM_HEADER_42")
                with mock.patch("gx_core.v3.materials._load_domain_previewers", return_value={".myext": f"{__name__}:_mock_domain_previewer"}):
                    pm = preview_material(fake_fits, query="ext=1")
                    self.assertEqual(pm["format"], "mock_custom")
                    self.assertEqual(pm["bytes"], 16)

                (sess.work_dir / "rt_test.py").write_text("print('hi')\n", encoding="utf-8")
                sp = load_python_script_spec(sess.work_dir / "rt_test.py")
                fake_envs = {
                    "mpi-env": {
                        "env_id": "mpi-env", "python": sys.executable, "prefix": "/opt/mpi",
                        "binaries": {}, "argv_prefix": ["mpirun", "-np", "4"], "env_allowlist": ["GX_TEST_ALLOW_VAR"],
                    }
                }
                with mock.patch("gx_core.v3.catalog.load_site_environments", return_value=fake_envs), \
                     mock.patch.dict(os.environ, {"GX_TEST_ALLOW_VAR": "allow_ok_123"}):
                    bcall = sp.to_bound_call(
                        run_id=sess.run_id, op_id="op_rt", edges=(), params=None,
                        ops={"env_id": "mpi-env"}, artifacts=sess.artifacts, store=store,
                        budget_ref=sess.budget_ref, work_dir=sess.work_dir,
                    )
                    self.assertIn("mpirun", bcall.argv_template)
                    self.assertEqual(bcall.launch_env.get("GX_TEST_ALLOW_VAR"), "allow_ok_123")
            finally:
                sess.close(); store.close()

    def test_04_zero_implicit_shell_kill_and_p1a_invariants(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p1a_exec_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            try:
                # 1. MCP slice returns RUNNING without killing; wait:<exec_id> completes and seals ONCE!
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_slice = sess.gx_exec("sleep 1.6 && echo LONG_OK > out/long_ok.txt")
                    self.assertEqual(r_slice.get("status"), "RUNNING", r_slice)
                    self.assertTrue(r_slice.get("still_running"))
                    self.assertFalse(r_slice.get("timed_out"))
                    eid_key = r_slice["exec_id"]
                    r_done = sess.gx_exec(f"wait:{eid_key}")
                    self.assertEqual(r_done["returncode"], 0, r_done)
                    self.assertEqual(len(r_done["sealed_outputs"]), 1)
                    self.assertEqual(r_done["sealed_outputs"][0]["path"], "out/long_ok.txt")

                    # 2. cancel:<exec_id> cleanly terminates background shell command
                    r_bg = sess.gx_exec("sleep 30")
                    self.assertEqual(r_bg.get("status"), "RUNNING")
                    r_can = sess.gx_exec(f"cancel:{r_bg['exec_id']}")
                    self.assertTrue(r_can.get("cancelled"))

                # 3. Explicit timeout_seconds still enforces caller-requested deadline
                r_to = sess.gx_exec("sleep 10", timeout_seconds=0.4)
                self.assertTrue(r_to["timed_out"])
                self.assertEqual(r_to["returncode"], -9)
            finally:
                sess.close(); store.close()

        # 4. P1a core invariants: 7 Lead tools <= 2800 B, 3 Blind tools, 0 semicolon-packed minification
        import tokenize

        lead_tools = resident_tool_schemas(blind=False)
        blind_tools = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead_tools), 7)
        self.assertEqual(len(blind_tools), 3)
        self.assertLessEqual(len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2800)
        v3_dir = _GX_H / "gx_core" / "v3"
        semicolon_hits = []
        for p in sorted(v3_dir.glob("*.py")):
            with p.open("rb") as fh:
                semicolon_hits.extend(
                    f"{p.name}:{tok.start[0]}"
                    for tok in tokenize.tokenize(fh.readline)
                    if tok.type == tokenize.OP and tok.string == ";"
                )
        self.assertEqual(semicolon_hits, [], f"semicolon-packed lines violate readability: {semicolon_hits}")


def _mock_domain_previewer(path: Path, *, query: str | None = None, max_image_bytes: int = 0) -> dict[str, Any]:
    return {"format": "mock_custom", "bytes": path.stat().st_size, "query": query, "preview": "ok"}


if __name__ == "__main__":
    unittest.main()
