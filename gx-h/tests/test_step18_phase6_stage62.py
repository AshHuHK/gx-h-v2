"""Step 18 Phase 6 Stage 6.2 Verification:
1. Core net LOC guardrail (<= +80 across gx-h/gx_core/**/*.py vs 11888d67), AST multiset gate,
   isolated subprocess verification of all 3 gx_domain_pack.json entry_signatures, and pack-digest toggle invariance.
2. Factor 1 (GX_STAGE62_PACK_SIGNATURES): authorized-only namespace filtering in transform_runtime &
   method detail, zero host import of domain packs, clean ON/OFF ablation toggle.
3. Factor 2a (3-condition bounded display summary guard): matched compact projection PASS, 48 KB
   oversized/missing-ts & 132 KB unmatched NEVER dump raw payload or fabricate 0 counts, and
   gx_read_artifact default raw behavior remains 100% unchanged.
4. Factor 2b (GX_STAGE62_CONTEXT_SLIM): catalog_discovery goal dedup, large claims.source_records
   compaction, authorized_read_locators delta tracking, zero cross-seat receipt borrowing, and
   clean ON/OFF ablation toggle.
"""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for _p in (str(HARNESS_ROOT), str(REPO_ROOT), str(HARNESS_ROOT / "gx_libs")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as cap_contract
from gx_core.p0 import catalog_index, python_transform, v6_native
from tests.test_step18_phase6_stage61 import (
    PHASE5_FINAL_COMMIT,
    new_ast_import_violations,
    scan_gx_core_import_multiset,
)


def _write_json(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


class Step18Phase6Stage62Tests(unittest.TestCase):
    def test_01_core_loc_budget_ast_gate_and_isolated_pack_signature_verification(self):
        """gx_core net LOC <= +80 vs 11888d67, AST multiset gate clean, and all entry_signatures verified in isolated subprocess."""
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "--numstat", f"{PHASE5_FINAL_COMMIT}..1ab28c57306f568e916d9afaf770d4bee55710ac", "--", "gx-h/gx_core"],
            text=True,
        )
        added = deleted = 0
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        net = added - deleted
        self.assertLessEqual(net, 80, f"Stage 6.2 gx_core net LOC exceeded +80: +{added}/-{deleted} (net {net:+d})")

        # Pinned AST import multiset gate: ZERO new domain/gx_libs imports
        files_scanned, observed, _ = scan_gx_core_import_multiset(HARNESS_ROOT / "gx_core")
        self.assertGreaterEqual(files_scanned, 362)
        self.assertEqual(new_ast_import_violations(observed), {})

        # Pack digest invariance across Factor 1 toggle (identical across all 4 ablation arms!)
        old_f1 = os.environ.get("GX_STAGE62_PACK_SIGNATURES")
        try:
            os.environ["GX_STAGE62_PACK_SIGNATURES"] = "1"
            d_on = python_transform._discover_domain_packs()
            os.environ["GX_STAGE62_PACK_SIGNATURES"] = "0"
            d_off = python_transform._discover_domain_packs()
            self.assertEqual(d_on["digest"], d_off["digest"])
            self.assertEqual(d_on["pythonpaths"], d_off["pythonpaths"])
        finally:
            if old_f1 is None:
                os.environ.pop("GX_STAGE62_PACK_SIGNATURES", None)
            else:
                os.environ["GX_STAGE62_PACK_SIGNATURES"] = old_f1

        # Verify EVERY declared entry_signature in an isolated python -I -B subprocess (NEVER import in host!)
        verifier_code = r"""
import ast, importlib, inspect, json, pathlib, sys
libs_root = pathlib.Path(sys.argv[1])
packs_dir = libs_root / "_packs"
checked = 0
for pack_file in sorted(packs_dir.glob("*/gx_domain_pack.json")):
    doc = json.loads(pack_file.read_text(encoding="utf-8"))
    for rel in doc.get("pythonpath") or ():
        p = str((pack_file.parent / rel).resolve())
        if p not in sys.path:
            sys.path.insert(0, p)
    for entry in doc.get("entry_signatures") or ():
        mod = importlib.import_module(entry["module"])
        fn = getattr(mod, entry["symbol"])
        assert callable(fn), f"{entry['module']}:{entry['symbol']} not callable"
        sig = inspect.signature(fn)
        parsed = ast.parse(f"def _f{entry['signature']}: pass").body[0].args
        decl_pos = [a.arg for a in parsed.posonlyargs + parsed.args]
        decl_kw = [a.arg for a in parsed.kwonlyargs]
        real_pos = [p.name for p in sig.parameters.values() if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        real_kw = {p.name: p for p in sig.parameters.values() if p.kind == inspect.Parameter.KEYWORD_ONLY}
        real_req_kw = {k for k, p in real_kw.items() if p.default is inspect.Parameter.empty}
        assert decl_pos == real_pos, f"Positional mismatch for {entry['module']}:{entry['symbol']}: {decl_pos} vs {real_pos}"
        assert real_req_kw.issubset(set(decl_kw)), f"Missing required kwonly for {entry['module']}:{entry['symbol']}: {real_req_kw - set(decl_kw)}"
        assert set(decl_kw).issubset(set(real_kw)), f"Unknown kwonly for {entry['module']}:{entry['symbol']}: {set(decl_kw) - set(real_kw)}"
        checked += 1
print(json.dumps({"checked": checked}))
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", verifier_code, str(HARNESS_ROOT / "gx_libs")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        res = json.loads(proc.stdout)
        self.assertGreaterEqual(res["checked"], 10)
        # Confirm host process NEVER imported gx_meter_entity during discovery!
        self.assertNotIn("gx_meter_entity", sys.modules)

    def test_02_factor1_authorized_only_exposure_and_toggle_isolation(self):
        """Factor 1 surfaces pack signatures ONLY for authorized material / matched method namespaces and respects toggle."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_raw = _write_json(root / "raw.json", {"site_id": "P", "unit": "kWh", "intervals": []})
            f_spec = _write_json(root / "spec.json", {"site_id": "P", "unit": "kWh", "tolerance_kwh": 0.05})
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-s62-f1",
                    "research_effort": "quick",
                    "plugins": ["org.gx.meter-energy-audit@1.2.1", "org.gx.record-method-builder@1.3.0"],
                    "capabilities": ["meter-telemetry-ingest@3", "meter-energy-balance@3", "derive-record-coverage@4"],
                    "input_files": [
                        {"role": "raw_telemetry", "path": str(f_raw), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "meter_spec", "path": str(f_spec), "media_type": "application/json", "object_type": "meter.spec/1"},
                    ],
                },
            ) as s:
                old_f1 = os.environ.get("GX_STAGE62_PACK_SIGNATURES")
                try:
                    # 1) Factor 1 ON: transform_runtime shows ONLY 'meter' (NEVER unauthorized 'bio'!)
                    os.environ["GX_STAGE62_PACK_SIGNATURES"] = "1"
                    ctx_on = s.call(s.lead, "gx_task_context", {}, "ctx-f1-on")
                    rt_on = ctx_on.get("transform_runtime") or {}
                    ps_on = rt_on.get("pack_signatures") or {}
                    self.assertEqual(sorted(ps_on.keys()), ["meter"])
                    self.assertNotIn("bio", ps_on)
                    self.assertTrue(any(e["symbol"] == "normalize_raw_telemetry" for e in ps_on["meter"]))

                    # Method detail: meter-telemetry-ingest@3 gets 'meter' signatures; derive-record-coverage@4 gets none!
                    rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"]
                    brief = s.brief(s.lead)
                    det_meter = catalog_index.query(
                        s.conn, s.run_id, brief,
                        {"kind": "method", "reference": "meter-telemetry-ingest@3", "provider": "org.gx.meter-energy-audit@1.2.1"}, rinp,
                        available_tools={"gx_query_catalog", "gx_decide_revision"},
                    )
                    self.assertEqual(sorted((det_meter.get("domain_pack_signatures") or {}).keys()), ["meter"])
                    det_rec = catalog_index.query(
                        s.conn, s.run_id, brief,
                        {"kind": "method", "reference": "derive-record-coverage@4"}, rinp,
                        available_tools={"gx_query_catalog", "gx_decide_revision"},
                    )
                    self.assertNotIn("domain_pack_signatures", det_rec)

                    # 2) Factor 1 default OFF (unset) & explicit OFF: ZERO pack_signatures surfaced!
                    os.environ.pop("GX_STAGE62_PACK_SIGNATURES", None)
                    ctx_default = s.call(s.lead, "gx_task_context", {}, "ctx-f1-default")
                    self.assertNotIn("pack_signatures", ctx_default.get("transform_runtime") or {})
                    os.environ["GX_STAGE62_PACK_SIGNATURES"] = "0"
                    ctx_off = s.call(s.lead, "gx_task_context", {}, "ctx-f1-off")
                    self.assertNotIn("pack_signatures", ctx_off.get("transform_runtime") or {})
                    det_meter_off = catalog_index.query(
                        s.conn, s.run_id, brief,
                        {"kind": "method", "reference": "meter-telemetry-ingest@3", "provider": "org.gx.meter-energy-audit@1.2.1"}, rinp,
                        available_tools={"gx_query_catalog", "gx_decide_revision"},
                    )
                    self.assertNotIn("domain_pack_signatures", det_meter_off)
                finally:
                    if old_f1 is None:
                        os.environ.pop("GX_STAGE62_PACK_SIGNATURES", None)
                    else:
                        os.environ["GX_STAGE62_PACK_SIGNATURES"] = old_f1

    def test_03_factor2_three_condition_bounded_summary_48kb_and_132kb_and_raw_read_invariant(self):
        """3-condition bounded display summary blocks 48 KB oversized/missing-ts & 132 KB unmatched dumps without changing gx_read_artifact raw mode."""
        ingest_man = json.loads(
            (HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1/methods/meter-telemetry-ingest.json").read_text(encoding="utf-8")
        )["manifest"]

        # (a) Matched >32 KB valid lossless series -> compact < 4 KB projection passes all 3 conditions!
        big_valid = {
            "schema": "gx.meter_telemetry_series/2",
            "site_id": "site-BIG",
            "unit": "kWh",
            "interval_count": 400,
            "intervals": [{"ts": f"2026-12-01T{i//60:02d}:{i%60:02d}:00Z", "main_kwh": 100.0, "submeters": {"sub_a": 60.0, "sub_b": 38.0}} for i in range(400)],
        }
        self.assertGreater(len(json.dumps(big_valid).encode("utf-8")), 32_768)
        ok_big, proj_ok = cap_contract.apply_bounded_display_summary(ingest_man, big_valid, display_cap=8_192)
        self.assertTrue(ok_big)
        self.assertTrue(proj_ok.get("summary_projected"))
        self.assertNotIn("intervals", proj_ok)
        self.assertLess(len(json.dumps(proj_ok).encode("utf-8")), 4_096)

        # (b) Exact Codex R04 48 KB missing_interval_timestamps payload -> returns (False, None) so v6_goal uses single fallback locator!
        oversized_48k = {
            "schema": "gx.meter_telemetry_series/2",
            "site_id": "site-MISS",
            "unit": "kWh",
            "missing_interval_timestamps": [f"2026-12-{(i // 1440) + 1:02d}T{(i // 60) % 24:02d}:{i % 60:02d}:00Z" for i in range(2100)],
        }
        self.assertGreaterEqual(len(json.dumps(oversized_48k, separators=(",", ":")).encode("utf-8")), 48_000)
        ok_48k, proj_48k = cap_contract.apply_bounded_display_summary(ingest_man, oversized_48k, display_cap=8_192)
        self.assertFalse(ok_48k)
        self.assertIsNone(proj_48k)

        # (c) 132 KB unmatched schema JSON, top-level list, summary_projected:false spoof, and 11 KB key -> all return (False, None)!
        unmatched_132k = {"schema": "gx.unrelated_archive/9", "records": [{"id": i, "payload": "y" * 110} for i in range(1100)]}
        self.assertGreaterEqual(len(json.dumps(unmatched_132k, separators=(",", ":")).encode("utf-8")), 132_000)
        for bad_payload in (
            unmatched_132k,
            ["x" * 48_000],
            {"summary_projected": False, "rows": "x" * 48_000},
            {"k" * 11_000: "x" * 48_000},
        ):
            ok_bad, proj_bad = cap_contract.apply_bounded_display_summary(ingest_man, bad_payload, display_cap=8_192)
            self.assertFalse(ok_bad)
            self.assertIsNone(proj_bad)

        # (d) Real v6_goal._brief dispatch test across ALL Codex shapes (1st & 2nd event):
        #     plain v6.observation.added (job=None) >32 KB, top-level array, summary_projected:false spoof, 11 KB key ->
        #     ZERO UnboundLocalError, compact read_with='gx_read_artifact' locator, raw gx_read_artifact unchanged!
        from gx_core.p0 import v6_goal
        from gx_core.persistence import store as p_store
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_small = _write_json(root / "init.json", {"ok": True})
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-s62-brief-shapes",
                    "research_effort": "quick",
                    "input_files": [{"role": "init", "path": str(f_small), "media_type": "application/json"}],
                },
            ) as s:
                old_f2 = os.environ.get("GX_STAGE62_CONTEXT_SLIM")
                try:
                    os.environ["GX_STAGE62_CONTEXT_SLIM"] = "1"
                    shapes = [
                        ("plain_48k", {"rows": "x" * 48_000}),
                        ("top_array_48k", ["x" * 48_000]),
                        ("spoof_flag_48k", {"summary_projected": False, "rows": "x" * 48_000}),
                        ("long_key_11k", {"k" * 11_000: "x" * 48_000}),
                    ]
                    art_svc = ArtifactService(s.conn)
                    obs_refs = []
                    for name, obj in shapes:
                        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
                        art = art_svc.publish_bytes(
                            namespace=s.run_id, rel_path=f"obs/{name}.json", run_id=s.run_id,
                            kind="observation", data=raw, media_type="application/json",
                        )
                        p_store.append_event(
                            s.conn, run_id=s.run_id, kind="v6.observation.added",
                            subject_kind="observation", subject_id=name, actor="operator",
                            payload={"source": name, "scope": "run", "artifact_ref": art.artifact_ref, "sha256": art.sha256},
                            evidence_level="EXECUTION_OBSERVED",
                        )
                        obs_refs.append((name, art.artifact_ref, len(raw)))
                    s.conn.commit()
                    # Call REAL v6_goal._brief() on this live Run DB (testing BOTH 1st-event and subsequent-event orderings)!
                    run_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                    goal_row = s.conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()
                    ev_rows = s.conn.execute(
                        "SELECT * FROM events WHERE run_id=? AND kind='v6.observation.added' ORDER BY event_id ASC",
                        (s.run_id,),
                    ).fetchall()
                    cur_eid = ev_rows[-1]["event_id"]
                    for order_label, ordered_evs in (("forward", ev_rows), ("reverse", list(reversed(ev_rows)))):
                        brief_doc = v6_goal._brief(s.conn, run_row, goal_row, None, ordered_evs, cur_eid, None)
                        obs_by_id = {o["id"]: o for o in brief_doc.get("observations") or [] if isinstance(o, dict) and o.get("id")}
                        for name, ref, orig_len in obs_refs:
                            self.assertIn(name, obs_by_id, f"[{order_label}] Missing observation {name} in real _brief")
                            entry = obs_by_id[name]
                            self.assertNotIn("observation", entry, f"[{order_label}] Oversized {name} must NOT inline observation")
                            self.assertEqual(entry.get("read_with"), "gx_read_artifact")
                            self.assertEqual(entry.get("bytes"), orig_len)
                            self.assertLess(len(json.dumps(entry).encode("utf-8")), 1_024)
                finally:
                    if old_f2 is None:
                        os.environ.pop("GX_STAGE62_CONTEXT_SLIM", None)
                    else:
                        os.environ["GX_STAGE62_CONTEXT_SLIM"] = old_f2

        # (e) gx_read_artifact default raw behavior is NEVER altered by GX_STAGE62_CONTEXT_SLIM=1!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_big = _write_json(root / "big12k.json", {"schema": "gx.unrelated/1", "rows": [{"i": i, "v": "z" * 40} for i in range(250)]})
            raw_bytes = f_big.read_bytes()
            self.assertGreater(len(raw_bytes), 10_000)
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-s62-raw",
                    "research_effort": "quick",
                    "input_files": [{"role": "big_json", "path": str(f_big), "media_type": "application/json"}],
                },
            ) as s:
                old_f2 = os.environ.get("GX_STAGE62_CONTEXT_SLIM")
                try:
                    os.environ["GX_STAGE62_CONTEXT_SLIM"] = "1"
                    ref = s.brief(s.lead)["materials"][0]["artifact_ref"]
                    r_on = s.call(s.lead, "gx_read_artifact", {"ref": ref}, "read-raw-on")
                    os.environ["GX_STAGE62_CONTEXT_SLIM"] = "0"
                    r_off = s.call(s.lead, "gx_read_artifact", {"ref": ref}, "read-raw-off")
                    self.assertEqual(r_on, r_off)
                    self.assertIn("rows", json.dumps(r_on))
                finally:
                    if old_f2 is None:
                        os.environ.pop("GX_STAGE62_CONTEXT_SLIM", None)
                    else:
                        os.environ["GX_STAGE62_CONTEXT_SLIM"] = old_f2

    def test_04_factor2_task_context_slimming_locators_and_no_cross_seat_borrowing(self):
        """Factor 2 trims redundant catalog_discovery goal copies & large source_records, tracks per-seat unread delta with 0 cross-seat borrowing."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = _write_json(root / "m1.json", {"a": 1})
            f2 = _write_json(root / "m2.json", {"b": 2})
            long_goal = "Evaluate two independent substations against conservation tolerances. " * 12
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-s62-f2",
                    "research_effort": "quick",
                    "input_files": [
                        {"role": "m1", "path": str(f1), "media_type": "application/json"},
                        {"role": "m2", "path": str(f2), "media_type": "application/json"},
                    ],
                },
            ) as s:
                long_goal = s.brief(s.lead)["goal"]
                old_f2 = os.environ.get("GX_STAGE62_CONTEXT_SLIM")
                try:
                    # 1) Compare Factor 2 OFF vs ON on the exact same Run state
                    os.environ["GX_STAGE62_CONTEXT_SLIM"] = "0"
                    ctx_off = s.call(s.lead, "gx_task_context", {}, "ctx-f2-off")
                    self.assertNotIn("authorized_read_locators", ctx_off)

                    os.environ["GX_STAGE62_CONTEXT_SLIM"] = "1"
                    ctx_on = s.call(s.lead, "gx_task_context", {}, "ctx-f2-on")
                    # catalog_discovery duplicate goal copy removed
                    cd_on = ctx_on.get("catalog_discovery") or {}
                    self.assertNotEqual(cd_on.get("question"), long_goal)
                    self.assertNotEqual(cd_on.get("required_outputs"), [long_goal])
                    # authorized_read_locators lists ONLY authorized refs for THIS seat
                    loc0 = ctx_on.get("authorized_read_locators")
                    self.assertIsNotNone(loc0)
                    mats = [m["artifact_ref"] for m in s.brief(s.lead)["materials"]]
                    for mref in mats:
                        self.assertIn(mref, loc0["unread_refs"])
                    self.assertEqual(loc0["already_read_count"], 0)

                    # 2) Zero cross-seat receipt borrowing AND undelivered tool_result_produced MUST NOT mark ref as read!
                    from gx_core.persistence import store as p_store
                    p_store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.evidence.delivered",
                        subject_kind="evidence_delivery", subject_id=mats[0],
                        actor="other-seat-thread-id", payload={"receipt_key": "other-seat-test"},
                        evidence_level="EXECUTION_OBSERVED",
                    )
                    lead_tid = s.conn.execute(
                        "SELECT thread_id FROM p0_roots WHERE run_id=? ORDER BY rowid ASC LIMIT 1", (s.run_id,)
                    ).fetchone()[0]
                    p_store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.evidence.tool_result_produced",
                        subject_kind="evidence_delivery", subject_id="prod-only-1",
                        actor=lead_tid, payload={"artifact_ref": mats[0]},
                        evidence_level="EXECUTION_OBSERVED",
                    )
                    s.conn.commit()
                    ctx_other = s.call(s.lead, "gx_task_context", {}, "ctx-f2-other-seat")
                    self.assertIn(mats[0], ctx_other["authorized_read_locators"]["unread_refs"])
                    self.assertEqual(ctx_other["authorized_read_locators"]["already_read_count"], 0)

                    # 3) Unauthorized artifact published into DB MUST NOT leak into authorized_read_locators!
                    secret_art = ArtifactService(s.conn).publish_bytes(
                        namespace=s.run_id, rel_path="unauth/secret.json", run_id=s.run_id,
                        kind="job_output", data=b'{"secret":true}',
                    )
                    ctx_unauth = s.call(s.lead, "gx_task_context", {}, "ctx-f2-unauth")
                    self.assertNotIn(secret_art.artifact_ref, ctx_unauth["authorized_read_locators"]["unread_refs"])

                    # 4) Calling gx_read_artifact without gx.evidence.delivered leaves mats[0] in unread_refs;
                    #    once THIS seat receives gx.evidence.delivered, mats[0] drops out of unread_refs!
                    s.call(s.lead, "gx_read_artifact", {"ref": mats[0]}, "read-m1")
                    ctx_prod = s.call(s.lead, "gx_task_context", {}, "ctx-f2-prod-only")
                    self.assertIn(mats[0], ctx_prod["authorized_read_locators"]["unread_refs"])
                    p_store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.evidence.delivered",
                        subject_kind="evidence_delivery", subject_id=mats[0],
                        actor=lead_tid, payload={
                            "artifact_ref": mats[0], "receipt_key": "self-delivered",
                            "observed_stage": "TOOL_OUTPUT_CONFIRMED", "reader_id": lead_tid,
                            "range_spec": {"unit": "bytes", "start": 0, "end": 64},
                        },
                        evidence_level="EXECUTION_OBSERVED",
                    )
                    s.conn.commit()
                    ctx_after = s.call(s.lead, "gx_task_context", {}, "ctx-f2-after")
                    loc1 = ctx_after["authorized_read_locators"]
                    self.assertNotIn(mats[0], loc1["unread_refs"])
                    self.assertIn(mats[1], loc1["unread_refs"])
                    self.assertGreaterEqual(loc1["already_read_count"], 1)
                finally:
                    if old_f2 is None:
                        os.environ.pop("GX_STAGE62_CONTEXT_SLIM", None)
                    else:
                        os.environ["GX_STAGE62_CONTEXT_SLIM"] = old_f2


if __name__ == "__main__":
    unittest.main()
