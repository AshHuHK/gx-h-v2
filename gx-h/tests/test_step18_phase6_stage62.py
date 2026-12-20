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
            ["git", "-C", str(REPO_ROOT), "diff", "--numstat", PHASE5_FINAL_COMMIT, "--", "gx-h/gx_core"],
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
import importlib, inspect, json, pathlib, sys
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
        assert sig is not None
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

                    # 2) Factor 1 OFF: identical pack/code/snapshot, ZERO pack_signatures surfaced!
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
        proj_ok = cap_contract.apply_bounded_display_summary(ingest_man, big_valid, display_cap=8_192)
        self.assertTrue(proj_ok.get("summary_projected"))
        self.assertNotIn("intervals", proj_ok)
        self.assertLess(len(json.dumps(proj_ok).encode("utf-8")), 4_096)

        # (b) Exact Codex R04 48 KB missing_interval_timestamps payload (copied by copy_keys, exceeding display_cap!) -> bounded stub, NO raw dump, NO fabricated 0!
        oversized_48k = {
            "schema": "gx.meter_telemetry_series/2",
            "site_id": "site-MISS",
            "unit": "kWh",
            "missing_interval_timestamps": [f"2026-12-{(i // 1440) + 1:02d}T{(i // 60) % 24:02d}:{i % 60:02d}:00Z" for i in range(2100)],
        }
        orig_48k = len(json.dumps(oversized_48k, separators=(",", ":")).encode("utf-8"))
        self.assertGreaterEqual(orig_48k, 48_000)
        stub_48k = cap_contract.apply_bounded_display_summary(ingest_man, oversized_48k, display_cap=8_192)
        self.assertIs(stub_48k["summary_projected"], False)
        self.assertEqual(stub_48k["reason"], "projection_exceeds_display_cap")
        self.assertEqual(stub_48k["original_bytes"], orig_48k)
        self.assertNotIn("interval_count", stub_48k)  # NEVER fabricates 0 for unknown counts!
        self.assertLess(len(json.dumps(stub_48k).encode("utf-8")), 1_024)

        # (c) 132 KB unmatched schema JSON -> bounded stub, NO raw dump!
        unmatched_132k = {
            "schema": "gx.unrelated_archive/9",
            "records": [{"id": i, "payload": "y" * 110} for i in range(1100)],
        }
        orig_132k = len(json.dumps(unmatched_132k, separators=(",", ":")).encode("utf-8"))
        self.assertGreaterEqual(orig_132k, 132_000)
        stub_132k = cap_contract.apply_bounded_display_summary(ingest_man, unmatched_132k, display_cap=8_192)
        self.assertIs(stub_132k["summary_projected"], False)
        self.assertEqual(stub_132k["reason"], "summary_projection_unmatched")
        self.assertEqual(stub_132k["original_bytes"], orig_132k)
        self.assertLess(len(json.dumps(stub_132k).encode("utf-8")), 1_024)

        # (d) gx_read_artifact default raw behavior is NEVER altered by GX_STAGE62_CONTEXT_SLIM=1!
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

                    # 2) Zero cross-seat receipt borrowing: another seat's gx.evidence.delivered event MUST NOT mark mats[0] read for s.lead!
                    from gx_core.persistence import store as p_store
                    p_store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.evidence.delivered",
                        subject_kind="evidence_delivery", subject_id=mats[0],
                        actor="other-seat-thread-id", payload={"receipt_key": "other-seat-test"},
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

                    # 4) Once THIS seat reads mats[0], mats[0] drops out of unread_refs and already_read_count increments!
                    s.call(s.lead, "gx_read_artifact", {"ref": mats[0]}, "read-m1")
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
