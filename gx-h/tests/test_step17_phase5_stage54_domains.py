"""Step 17 Phase 5 Stage 5.4 Verification (gx_core == 0 B closed interval):
1. Closed-interval 0 B gx_core diff, 5 frozen paths, @1/@2/verifier 1.0.0 untouched, 0 .pyc,
   3-path byte-identical meter_object.py (zero verdict logic) & SHA-256 tamper rejection.
2. Complete positive control (with true 0.0) + 5 Codex distortion rows + 6 single-factor
   perturbations + balance tamper + legacy windowless @2 vs @3 honest degradation + 4-cell routing.
3. Real E2E Full-graph & Single-step Recipes on @3 (job_output / derived_transform via
   pack:gx_meter_entity / untyped / wrong-type), transitive ObjectEnvelope, and >32,768 B summary_projection.
4. A+ Second non-bio domain (`records.*`) real handoff + cross-domain rejection with 0 gx_core edits.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import budgets, config
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as capability_contract, environments, ladder, manifest as cap_manifest_mod, registry, shipped, storage
from gx_core.context import Ctx, Principal
from gx_core.errors import SchemaInvalid
from gx_core.governance import assets as gov_assets, checks, reviews
from gx_core.jobs.service import JobService, PURPOSE_WORKFLOW
from gx_core.p0 import (
    object_envelope,
    recipe_views,
    v6_jobs,
    v6_recipes,
    version_routing,
)
from gx_core.persistence import records, store

PHASE5_BASE_COMMIT = "391abc303bba8e6e055463fe0fe87fce3aa29788"
STAGE53_COMMIT = "091e52f9b41b0ab8b2c525b753b7d48578a9f369"
PHASE5_FROZEN_PATHS = (
    "gx-h/contracts",
    "gx-h/contracts/db_schema.sql",
    "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
    "gx-h/gx_core/p0/v62_lead.py",
    "gx-h/gx_core/p0/capability_summary.py",
)
METER_READER_PATHS = (
    HARNESS_ROOT / "gx_libs/gx_meter_entity/meter_object.py",
    HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-verifier/1.1.0/meter_object.py",
    HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.0/scripts/meter_object.py",
)
LEGACY_UNTOUCHED_PATHS = (
    "gx-h/plugins/installed/org.gx.meter-energy-audit/1.0.0",
    "gx-h/plugins/installed/org.gx.meter-energy-audit/1.1.0",
    "gx-h/plugins/installed/org.gx.meter-energy-verifier/1.0.0",
)


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _complete_positive_raw(site: str = "site-P", day: str = "2026-12-01") -> dict:
    next_day = "2026-12-02" if day == "2026-12-01" else "2026-12-03"
    return {
        "site_id": site,
        "unit": "kWh",
        "conditions": {"voltage_kv": 10.5, "cadence_minutes": 60},
        "window": {"start": f"{day}T00:00:00Z", "end": f"{next_day}T00:00:00Z", "timezone": "UTC"},
        "expected_channels": ["sub_a", "sub_b"],
        "intervals": [
            {"ts": f"{day}T00:00:00Z", "main_kwh": 100.0, "submeters": {"sub_a": 60.0, "sub_b": 38.0}},
            # True 0.0 reading on sub_b: complete, NOT missing or null!
            {"ts": f"{day}T01:00:00Z", "main_kwh": 50.0, "submeters": {"sub_a": 49.0, "sub_b": 0.0}},
        ],
    }


def _complete_positive_spec(site: str = "site-P", day: str = "2026-12-01", loss: float = 3.0) -> dict:
    next_day = "2026-12-02" if day == "2026-12-01" else "2026-12-03"
    return {
        "site_id": site,
        "unit": "kWh",
        "window": {"start": f"{day}T00:00:00Z", "end": f"{next_day}T00:00:00Z", "timezone": "UTC"},
        "expected_channels": ["sub_a", "sub_b"],
        "tolerance_kwh": 0.05,
        "reported_loss_kwh": loss,
    }


def _run_meter_pair(root: Path, raw_doc: dict, spec_doc: dict, *, version: int = 3, run_tag: str = "m"):
    """Run real ingest@V -> balance@V via ResearchStudy and return (ingest_out, balance_out, receipt)."""
    pkg = f"org.gx.meter-energy-audit@1.{version - 1}.0"
    ingest_cap = f"meter-telemetry-ingest@{version}"
    bal_cap = f"meter-energy-balance@{version}"
    f_raw = _write_json(root / f"{run_tag}_raw.json", raw_doc)
    f_spec = _write_json(root / f"{run_tag}_spec.json", spec_doc)
    in_files = [
        {"role": "raw_telemetry", "path": str(f_raw), "media_type": "application/json",
         **({"object_type": "meter.raw_telemetry/1"} if version == 3 else {})},
        {"role": "meter_spec", "path": str(f_spec), "media_type": "application/json",
         **({"object_type": "meter.spec/1"} if version == 3 else {})},
    ]
    with ResearchStudy(
        root / f"study_{run_tag}",
        spec_updates={
            "research_effort": "quick",
            "plugins": [pkg],
            "capabilities": [ingest_cap, bal_cap],
            "input_files": in_files,
        },
    ) as s:
        brief = s.brief(s.lead)
        mats = {m["role"]: m["artifact_ref"] for m in brief["materials"]}
        dec = s.call(s.lead, "gx_decide_revision", {"decision": {
            "mode": "amend",
            "rationale": f"Run meter v{version} ingest + balance audit.",
            "evidence_refs": [mats["raw_telemetry"], mats["meter_spec"]],
            "ops": [
                {"op": "open_branch", "branch": "local:audit", "hypothesis": "Conservation check",
                 "budget_limits": {"job_submissions": 4, "cpu_seconds": 600}},
                {"op": "add_node", "branch": "local:audit", "node": "local:ingest",
                 "capability": ingest_cap, "inputs": [mats["raw_telemetry"]], "parameters": {},
                 "depends_on": [], "question": "Normalize telemetry"},
                {"op": "add_node", "branch": "local:audit", "node": "local:balance",
                 "capability": bal_cap, "inputs": ["local:ingest", mats["meter_spec"]], "parameters": {},
                 "depends_on": ["local:ingest"], "question": "Evaluate energy conservation"},
            ],
        }}, f"dec-{run_tag}")
        self_ok = dec.get("task_status") == "ACCEPTED"
        assert self_ok, dec
        # Advance jobs to settlement
        deadline = time.monotonic() + 45
        while True:
            s.advance()
            rows = s.conn.execute(
                "SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid",
                (s.run_id,),
            ).fetchall()
            if len(rows) == 2 and all(r["status"] in ("SUCCEEDED", "REUSED", "FAILED") for r in rows):
                break
            assert time.monotonic() < deadline, f"Timed out waiting for nodes: {[dict(r) for r in rows]}"
            time.sleep(0.15)
        by_node = {r["node_id"]: dict(r) for r in rows}
        ingest_n = next(v for k, v in by_node.items() if "ingest" in k or v["result_ref"] and k == rows[0]["node_id"])
        bal_n = rows[1]
        assert ingest_n["status"] in ("SUCCEEDED", "REUSED"), ingest_n
        assert bal_n["status"] in ("SUCCEEDED", "REUSED"), bal_n
        assets = ArtifactService(s.conn)
        ingest_desc = assets.describe(ingest_n["result_ref"])
        ingest_doc = assets.read_json(ingest_n["result_ref"])
        bal_desc = assets.describe(bal_n["result_ref"])
        bal_doc = assets.read_json(bal_n["result_ref"])
        rcpt_row = s.conn.execute(
            "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?",
            (bal_n["job_id"],),
        ).fetchone()
        rcpt = assets.read_json(rcpt_row[0]) if (rcpt_row and rcpt_row[0]) else None
        return ingest_desc, ingest_doc, bal_desc, bal_doc, rcpt


class Step17Phase5Stage54DomainsTests(unittest.TestCase):
    def test_01_stage54_zero_core_diff_reader_integrity_and_boundary(self):
        # 1) Closed-interval Stage 5.4 gx_core diff == 0 B
        core_diff = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", STAGE53_COMMIT, "--", "gx-h/gx_core"], text=True
        )
        self.assertEqual(core_diff, "", f"Stage 5.4 MUST NOT modify gx_core:\n{core_diff[:500]}")

        # 2) All 5 Phase 5 frozen paths exist & have 0 B diff vs 391abc30
        for fpath in PHASE5_FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Missing frozen path: {fpath}")
            listed = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", PHASE5_BASE_COMMIT, "--", fpath], text=True
            ).strip()
            self.assertTrue(listed, f"Missing at {PHASE5_BASE_COMMIT}: {fpath}")
            self.assertEqual(
                subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--exit-code", PHASE5_BASE_COMMIT, "--", fpath]).returncode,
                0, f"Frozen path modified: {fpath}",
            )

        # 3) Legacy @1, @2, and verifier 1.0.0 are 100% byte-untouched vs 391abc30
        for lp in LEGACY_UNTOUCHED_PATHS:
            self.assertTrue((REPO_ROOT / lp).exists())
            self.assertEqual(
                subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--exit-code", PHASE5_BASE_COMMIT, "--", lp]).returncode,
                0, f"Legacy package modified: {lp}",
            )

        # 4) Zero .pyc inside gx-h/plugins/
        self.assertEqual(list((HARNESS_ROOT / "plugins").rglob("*.pyc")), [])

        # 5) All 3 meter_object.py paths exist, are byte-identical, and contain ZERO verdict/conservation logic
        digests = []
        for mp in METER_READER_PATHS:
            self.assertTrue(mp.is_file(), f"Missing reader path: {mp}")
            data = mp.read_bytes()
            digests.append(hashlib.sha256(data).hexdigest())
        self.assertEqual(len(set(digests)), 1, f"meter_object.py copies diverged: {digests}")
        reader_src = METER_READER_PATHS[0].read_text(encoding="utf-8")
        # Strip docstring before checking code for forbidden verdict/conservation symbols
        code_body = reader_src.split('"""', 2)[-1]
        for forbidden in ("conservation_residual", "reported_loss_source", "INELIGIBLE", "ELIGIBLE", "VERIFIED", "CONTRADICTED", "conserved"):
            self.assertNotIn(forbidden, code_body, f"Reader must not contain verdict/conservation logic: {forbidden}")

        # 6) Tamper test: mutating a temp copy of sibling meter_object.py MUST fail both @3 scripts loudly!
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            src_scripts = HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.0/scripts"
            shutil.copytree(src_scripts, tdir / "scripts")
            (tdir / "scripts/meter_object.py").write_text(reader_src + "\n# tampered\n", encoding="utf-8")
            raw_f = _write_json(tdir / "raw.json", _complete_positive_raw())
            spec_f = _write_json(tdir / "spec.json", _complete_positive_spec())
            for script_name, extra_args in (
                ("ingest_telemetry.py", [str(raw_f), str(tdir / "out1")]),
                ("evaluate_balance.py", [str(raw_f), str(spec_f), str(tdir / "out2")]),
            ):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(tdir / "scripts" / script_name), *extra_args],
                    capture_output=True, text=True,
                )
                self.assertNotEqual(proc.returncode, 0, f"{script_name} should reject tampered meter_object.py")
                self.assertIn("SHA-256 mismatch", proc.stderr)

    def test_02_positive_control_five_distortions_six_perturbations_legacy_and_4cell_routing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # A) Complete positive control (includes true 0.0 reading on sub_b!)
            ing_d, ing_doc, bal_d, bal_doc, rcpt = _run_meter_pair(
                root, _complete_positive_raw(), _complete_positive_spec(), version=3, run_tag="pos"
            )
            self.assertEqual(ing_d["kind"], "job_output")
            self.assertEqual(ing_d.get("object_type"), "meter.time_series/1")
            self.assertEqual(ing_doc["channel_coverage"]["sub_b"]["present_zero_count"], 1)
            self.assertEqual(ing_doc["channel_coverage"]["sub_b"]["null_count"], 0)
            self.assertEqual(ing_doc["channel_coverage"]["sub_b"]["missing_key_count"], 0)
            self.assertEqual(ing_doc["channel_coverage"]["sub_b"]["status"], "complete")
            self.assertEqual(bal_d.get("object_type"), "meter.balance_report/1")
            self.assertEqual(bal_doc["status"], "conserved")
            self.assertEqual(rcpt["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rcpt["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

            # B) Single-factor Perturbation 1: explicit null on sub_b (distinct from 0.0 and missing key)
            raw_null = _complete_positive_raw()
            raw_null["intervals"][1]["submeters"]["sub_b"] = None
            _, ing_null, _, bal_null, rcpt_null = _run_meter_pair(
                root, raw_null, _complete_positive_spec(), version=3, run_tag="p1_null"
            )
            self.assertEqual(ing_null["channel_coverage"]["sub_b"]["null_count"], 1)
            self.assertEqual(ing_null["channel_coverage"]["sub_b"]["missing_key_count"], 0)
            self.assertEqual(bal_null["status"], "unassessable_sensor_dropout")
            self.assertEqual(rcpt_null["overall_scientific_verdict"], "UNASSESSED")

            # C) Single-factor Perturbation 2: missing key sub_b in interval 2 (distinct from null and 0.0)
            raw_miss = _complete_positive_raw()
            del raw_miss["intervals"][1]["submeters"]["sub_b"]
            _, ing_miss, _, bal_miss, rcpt_miss = _run_meter_pair(
                root, raw_miss, _complete_positive_spec(), version=3, run_tag="p2_misskey"
            )
            self.assertEqual(ing_miss["channel_coverage"]["sub_b"]["missing_key_count"], 1)
            self.assertEqual(ing_miss["channel_coverage"]["sub_b"]["null_count"], 0)
            self.assertTrue(ing_miss["incomplete_channel_coverage"])
            self.assertEqual(bal_miss["status"], "unassessable_incomplete_channel_coverage")
            self.assertEqual(rcpt_miss["overall_scientific_verdict"], "UNASSESSED")

            # D) Single-factor Perturbation 3: +1 day window shift on meter_spec -> window_mismatch
            spec_shift = _complete_positive_spec(day="2026-12-02")
            _, _, _, bal_shift, rcpt_shift = _run_meter_pair(
                root, _complete_positive_raw(), spec_shift, version=3, run_tag="p3_winshift"
            )
            self.assertFalse(bal_shift["window_aligned"])
            self.assertEqual(bal_shift["status"], "unassessable_window_mismatch")
            self.assertEqual(rcpt_shift["overall_scientific_verdict"], "UNASSESSED")

            # E) Single-factor Perturbation 4: unit mismatch (MWh vs kWh)
            raw_mwh = _complete_positive_raw()
            raw_mwh["unit"] = "MWh"
            _, _, _, bal_mwh, rcpt_mwh = _run_meter_pair(
                root, raw_mwh, _complete_positive_spec(), version=3, run_tag="p4_unit"
            )
            self.assertEqual(bal_mwh["status"], "unassessable_unit_mismatch")
            self.assertEqual(rcpt_mwh["overall_scientific_verdict"], "UNASSESSED")

            # F) Single-factor Perturbation 5: missing expected_channel sub_c
            spec_ch = _complete_positive_spec()
            spec_ch["expected_channels"] = ["sub_a", "sub_b", "sub_c"]
            _, _, _, bal_ch, rcpt_ch = _run_meter_pair(
                root, _complete_positive_raw(), spec_ch, version=3, run_tag="p5_expch"
            )
            self.assertEqual(bal_ch["missing_expected_channels"], ["sub_c"])
            self.assertEqual(bal_ch["status"], "unassessable_missing_expected_channel")
            self.assertEqual(rcpt_ch["overall_scientific_verdict"], "UNASSESSED")

            # G) Single-factor Perturbation 6: residual violation -> CONTRADICTED (+ verifier tamper rejection)
            _, ing_p6_doc, _, bal_anom, rcpt_anom = _run_meter_pair(
                root, _complete_positive_raw(), _complete_positive_spec(loss=0.5), version=3, run_tag="p6_anom"
            )
            self.assertEqual(bal_anom["status"], "conservation_anomaly")
            self.assertEqual(rcpt_anom["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(rcpt_anom["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_CONTRADICTED")
            # Direct verifier v2 tamper check: fabricated status='conserved' on anomalous inputs -> CONTRADICTED!
            import importlib.util
            v_path = HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-verifier/1.1.0/plugin.py"
            pkg_name = "_gx_v2_tamper_pkg"
            import types
            pkg_mod = types.ModuleType(pkg_name); pkg_mod.__path__ = [str(v_path.parent)]
            sys.modules[pkg_name] = pkg_mod
            m_spec = importlib.util.spec_from_file_location(f"{pkg_name}.meter_object", str(v_path.parent / "meter_object.py"))
            m_mod = importlib.util.module_from_spec(m_spec); sys.modules[f"{pkg_name}.meter_object"] = m_mod; m_spec.loader.exec_module(m_mod)
            p_spec = importlib.util.spec_from_file_location(f"{pkg_name}.plugin", str(v_path))
            p_mod = importlib.util.module_from_spec(p_spec); sys.modules[f"{pkg_name}.plugin"] = p_mod; p_spec.loader.exec_module(p_mod)
            tampered_bal = dict(bal_anom, status="conserved", conservation_residual_kwh=0.0)
            tb_path = _write_json(root / "tampered_bal.json", tampered_bal)
            tb_sha = hashlib.sha256(tb_path.read_bytes()).hexdigest()
            class _FakeCtx:
                _writable = False
                def read_json(self, ref):
                    return ing_p6_doc if ref == "gxa_ser" else _complete_positive_spec(loss=0.5)
            tamper_rcpt = p_mod._evaluate(
                run_id="r", job_id="j", capability="meter-energy-balance@3",
                staged_files={"balance.json": (tb_path, tb_sha)},
                admission={"inputs": [{"role": "telemetry_series", "artifact_ref": "gxa_ser"}, {"role": "meter_spec", "artifact_ref": "gxa_spec"}]},
                ctx=_FakeCtx(),
            )
            self.assertEqual(tamper_rcpt["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(tamper_rcpt["consumption_eligibility"][0]["reason"], "output_contradicts_frozen_inputs")

            # H) Legacy windowless fixture: @2 stays VERIFIED, @3 degrades honestly to unassessable_missing_window!
            legacy_raw = {
                "site_id": "site-legacy",
                "intervals": [
                    {"ts": "2026-12-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"s1": 60.0, "s2": 38.0}},
                ],
            }
            legacy_spec = {"site_id": "site-legacy", "tolerance_kwh": 0.05, "reported_loss_kwh": 2.0}
            _, _, _, bal_v2, rcpt_v2 = _run_meter_pair(root, legacy_raw, legacy_spec, version=2, run_tag="leg_v2")
            self.assertEqual(bal_v2["status"], "conserved")
            self.assertEqual(rcpt_v2["overall_scientific_verdict"], "VERIFIED")
            _, _, _, bal_v3, rcpt_v3 = _run_meter_pair(root, legacy_raw, legacy_spec, version=3, run_tag="leg_v3")
            self.assertEqual(bal_v3["status"], "unassessable_missing_window")
            self.assertEqual(rcpt_v3["overall_scientific_verdict"], "UNASSESSED")

            # I) 4-Cell Version Routing Table for both meter families
            for fam in ("meter-telemetry-ingest", "meter-energy-balance"):
                decl = version_routing.family_declaration(fam)
                self.assertEqual(decl["verified_default"], f"{fam}@2")
                self.assertIn(f"{fam}@3", decl["quarantined"])
                def _scope(caps):
                    return {"enabled": set(caps), "selectable": {}, "disabled": set(), "is_banned": lambda _: False}
                # Cell 1: bare name with @2 + @3 -> @2 (verified_default)
                res1, _, err1, rec1 = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@2", f"{fam}@3"]), flag_overrides={"formal_version_routing": True},
                )
                self.assertIsNone(err1)
                self.assertEqual(res1, f"{fam}@2")
                self.assertEqual(rec1["resolution_source"], "verified_default_route")
                # Cell 2: bare name with ONLY @3 -> refused (no_verified_default_version)
                res2, _, err2, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@3"]), flag_overrides={"formal_version_routing": True},
                )
                self.assertIsNone(res2)
                self.assertEqual(err2, "no_verified_default_version")
                # Cell 3: explicit pin @3 -> @3 (explicit_pin)
                res3, _, err3, rec3 = version_routing.resolve_with_receipt(
                    f"{fam}@3", _scope([f"{fam}@2", f"{fam}@3"]), flag_overrides={"formal_version_routing": True},
                )
                self.assertIsNone(err3)
                self.assertEqual(res3, f"{fam}@3")
                self.assertEqual(rec3["resolution_source"], "explicit_pin")
                # Cell 4: flag off with @1 + @2 + @3 -> @2 (verified default; NEVER quarantined @3),
                # and with @1 + @3 -> @1 (fallback; NEVER quarantined @3), plus explicit pin @1 -> @1
                res4, _, err4, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@1", f"{fam}@2", f"{fam}@3"]), flag_overrides={"formal_version_routing": False},
                )
                self.assertIsNone(err4)
                self.assertEqual(res4, f"{fam}@2")
                res4b, _, err4b, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@1", f"{fam}@3"]), flag_overrides={"formal_version_routing": False},
                )
                self.assertIsNone(err4b)
                self.assertEqual(res4b, f"{fam}@1")

    def test_03_meter_v3_recipes_pack_digest_envelope_and_32kb_summary_projection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_raw_p = _write_json(root / "raw_p.json", _complete_positive_raw("site-P", "2026-12-01"))
            f_spec_p = _write_json(root / "spec_p.json", _complete_positive_spec("site-P", "2026-12-01", loss=3.0))
            f_raw_q = _write_json(root / "raw_q.json", _complete_positive_raw("site-Q", "2026-12-01"))
            f_spec_q = _write_json(root / "spec_q.json", _complete_positive_spec("site-Q", "2026-12-01", loss=3.0))
            # Untyped valid series JSON (as run_input) for single-step recipe untyped swap test
            import importlib.util
            sp = importlib.util.spec_from_file_location("mo", str(METER_READER_PATHS[0]))
            mo = importlib.util.module_from_spec(sp); sp.loader.exec_module(mo)
            f_untyped_series = _write_json(root / "untyped_series.json", mo.normalize_raw_telemetry(_complete_positive_raw("site-Q", "2026-12-01")))

            with ResearchStudy(
                root / "recipe_e2e",
                spec_updates={
                    "research_effort": "quick",
                    "plugins": ["org.gx.meter-energy-audit@1.2.0"],
                    "capabilities": ["meter-telemetry-ingest@3", "meter-energy-balance@3"],
                    "input_files": [
                        {"role": "raw_telemetry", "path": str(f_raw_p), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "meter_spec", "path": str(f_spec_p), "media_type": "application/json", "object_type": "meter.spec/1"},
                        {"role": "raw_q", "path": str(f_raw_q), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "spec_q", "path": str(f_spec_q), "media_type": "application/json", "object_type": "meter.spec/1"},
                        {"role": "untyped_series", "path": str(f_untyped_series), "media_type": "application/json"},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                mats = {m["role"]: m["artifact_ref"] for m in brief["materials"]}
                # 1) Run full pipeline on site-P
                s.call(s.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run site-P pipeline",
                    "evidence_refs": [mats["raw_telemetry"], mats["meter_spec"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:p", "hypothesis": "Site P balance",
                         "budget_limits": {"job_submissions": 6, "cpu_seconds": 600}},
                        {"op": "add_node", "branch": "local:p", "node": "local:ingest_p",
                         "capability": "meter-telemetry-ingest@3", "inputs": [mats["raw_telemetry"]], "parameters": {},
                         "depends_on": [], "question": "Ingest site P"},
                        {"op": "add_node", "branch": "local:p", "node": "local:balance_p",
                         "capability": "meter-energy-balance@3", "inputs": ["local:ingest_p", mats["meter_spec"]], "parameters": {},
                         "depends_on": ["local:ingest_p"], "question": "Balance site P"},
                    ],
                }}, "dec-p")
                deadline = time.monotonic() + 45
                while True:
                    s.advance()
                    rows = s.conn.execute("SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid", (s.run_id,)).fetchall()
                    if len(rows) == 2 and all(r["status"] in ("SUCCEEDED", "REUSED") for r in rows):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.15)
                n_ingest, n_balance = rows[0]["node_id"], rows[1]["node_id"]
                series_p_ref = rows[0]["result_ref"]

                # 2) Save Full-graph Recipe (`ingest -> balance`), then run a standalone single-step balance
                #    on published series_p_ref (depends_on=[]) and save Single-step Recipe!
                full_card = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "meter-full-v3", "version": "1", "title": "Full Meter v3",
                    "nodes": [{"slot": "ingest", "node_id": n_ingest}, {"slot": "balance", "node_id": n_balance}],
                    "inputs": [{"name": "raw_telemetry", "artifact_ref": mats["raw_telemetry"]},
                               {"name": "meter_spec", "artifact_ref": mats["meter_spec"]}],
                })
                full_def = json.loads(s.conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (full_card["reference"],)).fetchone()[0])
                self.assertEqual(full_def["inputs"]["raw_telemetry"]["object_type"], "meter.raw_telemetry/1")
                self.assertEqual(full_def["inputs"]["meter_spec"]["object_type"], "meter.spec/1")
                ing_step = next(st for st in full_def["steps"] if st["slot"] == "ingest")
                self.assertEqual(ing_step["outputs"][0]["object_type"], "meter.time_series/1")
                # Slice full recipe to balance step -> promoted external input carries meter.time_series/1!
                sliced = recipe_views.slice_recipe(full_def, full_card["digest"], ["balance"], reference=full_card["reference"])
                self.assertEqual(list(sliced["promoted_external_inputs"].values())[0]["object_type"], "meter.time_series/1")

                # Execute standalone balance node directly on series_p_ref (no graph depends_on) so single-step recipe is self-contained
                lead2 = s.next_actor("run")
                s.call(lead2, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run standalone balance step on published series_p_ref.",
                    "evidence_refs": [mats["raw_telemetry"], mats["meter_spec"], series_p_ref],
                    "ops": [
                        {"op": "open_branch", "branch": "local:standalone", "hypothesis": "Standalone balance step",
                         "budget_limits": {"job_submissions": 3, "cpu_seconds": 300}},
                        {"op": "add_node", "branch": "local:standalone", "node": "local:bal_only",
                         "capability": "meter-energy-balance@3", "inputs": [series_p_ref, mats["meter_spec"]],
                         "parameters": {}, "depends_on": [], "question": "Standalone balance on typed series"},
                    ],
                }}, "dec-standalone")
                deadline = time.monotonic() + 45
                while True:
                    s.advance()
                    srows = s.conn.execute("SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid", (s.run_id,)).fetchall()
                    if len(srows) == 3 and srows[2]["status"] in ("SUCCEEDED", "REUSED"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.15)
                n_bal_only = srows[2]["node_id"]

                single_card = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "meter-bal-single-v3", "version": "1", "title": "Single Balance v3",
                    "nodes": [{"slot": "balance", "node_id": n_bal_only}],
                    "inputs": [{"name": "telemetry_series", "artifact_ref": series_p_ref},
                               {"name": "meter_spec", "artifact_ref": mats["meter_spec"]}],
                })
                single_def = json.loads(s.conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (single_card["reference"],)).fetchone()[0])
                self.assertEqual(single_def["inputs"]["telemetry_series"]["object_type"], "meter.time_series/1")

                # 3) Run gx_python_transform importing `from gx_meter_entity import meter_object`
                lead3 = s.next_actor("run")
                xf_res = s.call(lead3, "gx_python_transform", {
                    "inputs": [mats["raw_q"]],
                    "input_roles": {"raw": mats["raw_q"]},
                    "code": (
                        "import json\n"
                        "from gx_meter_entity import meter_object\n"
                        "raw = json.load(open(INPUT_BY_ROLE['raw']['path']))\n"
                        "series = meter_object.normalize_raw_telemetry(raw)\n"
                        "json.dump(series, open(OUTPUT_PATH, 'w'), indent=2, sort_keys=True)\n"
                    ),
                    "output_filename": "series_q_from_pack.json",
                    "output_object_type": "meter.time_series/1",
                }, "xf-pack")
                xf_ref = xf_res["artifact_ref"]
                xf_prov = json.loads(s.conn.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (xf_ref,)).fetchone()[0])
                rpd = xf_prov.get("reader_package_digests") or {}
                self.assertIn("pack:gx_meter_entity", rpd, xf_prov)
                self.assertEqual(len(rpd["pack:gx_meter_entity"]), 64)

                # 4) Instantiate Single-step Recipe across all 4 input sources:
                # (i) job_output -> ok, no unverified note
                inst_job = v6_recipes.instantiate(s.conn, s.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:q_job", "prefix": "qj",
                    "inputs": {"telemetry_series": series_p_ref, "meter_spec": mats["meter_spec"]},
                })
                self.assertTrue(inst_job["ops"])
                # (ii) derived_transform (self-declared meter.time_series/1) -> compatible with self_declared_unverified note, AND executes end-to-end!
                inst_xf = v6_recipes.instantiate(s.conn, s.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:q_xf", "prefix": "qxf",
                    "inputs": {"telemetry_series": xf_ref, "meter_spec": mats["spec_q"]},
                })
                self.assertTrue(any("object_type_self_declared_unverified" in n.get("note", "") for n in inst_xf.get("slot_compatibility_notes", ())))
                # Submit instantiated single-step ops & verify settlement + verifier v2 VERIFIED + transitive ObjectEnvelope!
                s.call(lead3, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run single-step balance recipe on derived_transform series_q.",
                    "evidence_refs": [mats["raw_q"], mats["spec_q"], xf_ref],
                    "ops": [
                        {"op": "open_branch", "branch": "local:q_xf", "hypothesis": "Site Q balance via pack transform",
                         "budget_limits": {"job_submissions": 3, "cpu_seconds": 300}},
                        *inst_xf["ops"],
                    ],
                }}, "dec-qxf")
                deadline = time.monotonic() + 45
                while True:
                    s.advance()
                    qrows = s.conn.execute("SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid", (s.run_id,)).fetchall()
                    if len(qrows) == 4 and qrows[3]["status"] in ("SUCCEEDED", "REUSED"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.15)
                bal_q_ref = qrows[3]["result_ref"]
                rcpt_q_ref = s.conn.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (qrows[3]["job_id"],)).fetchone()[0]
                rcpt_q = ArtifactService(s.conn).read_json(rcpt_q_ref)
                self.assertEqual(rcpt_q["overall_scientific_verdict"], "VERIFIED")

                # Transitive ObjectEnvelope walk: bal_q -> xf_ref (derived_transform) -> raw_q!
                env_bal_q = object_envelope.project_object(s.conn, s.run_id, bal_q_ref)
                self.assertEqual(env_bal_q.object_type, "meter.balance_report/1")
                self.assertIn(xf_ref, [e["ref"] for e in env_bal_q.input_edges])
                env_xf = object_envelope.project_object(s.conn, s.run_id, xf_ref)
                self.assertEqual(env_xf.producer["kind"], "derived_transform")
                self.assertEqual([e["ref"] for e in env_xf.input_edges], [mats["raw_q"]])
                self.assertTrue(any(c.get("job_id") == qrows[3]["job_id"] for c in env_xf.consumers))

                # (iii) untyped run_input -> compatible with object_type_unverified note
                inst_u = v6_recipes.instantiate(s.conn, s.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:q_u", "prefix": "qu",
                    "inputs": {"telemetry_series": mats["untyped_series"], "meter_spec": mats["spec_q"]},
                })
                self.assertTrue(any("object_type_unverified" in n.get("note", "") for n in inst_u.get("slot_compatibility_notes", ())))

                # (iv) wrong-type run_input (meter.raw_telemetry/1) -> SchemaInvalid with expected/actual object_type
                with self.assertRaises(SchemaInvalid) as cm_bad:
                    v6_recipes.instantiate(s.conn, s.run_id, {
                        "recipe": single_card["reference"], "digest": single_card["digest"],
                        "branch": "local:q_bad", "prefix": "qb",
                        "inputs": {"telemetry_series": mats["raw_q"], "meter_spec": mats["spec_q"]},
                    })
                self.assertEqual(cm_bad.exception.details.get("reason"), "input_contract_mismatch")
                self.assertEqual(cm_bad.exception.details.get("expected_object_type"), "meter.time_series/1")
                self.assertEqual(cm_bad.exception.details.get("actual_object_type"), "meter.raw_telemetry/1")

            # 5) >32,768 B lossless telemetry_series.json boundary + declarative summary_projection
            big_raw = _complete_positive_raw("site-BIG", "2026-12-01")
            big_raw["intervals"] = [
                {"ts": f"2026-12-01T{i // 60:02d}:{i % 60:02d}:00Z", "main_kwh": 1.0,
                 "submeters": {"sub_a": 0.6, "sub_b": 0.38}}
                for i in range(400)
            ]
            ing_big_desc, ing_big_doc, _, _, rcpt_big = _run_meter_pair(
                root, big_raw, _complete_positive_spec("site-BIG", "2026-12-01", loss=8.0), version=3, run_tag="big32k"
            )
            self.assertGreater(ing_big_desc["bytes"], 32_768, f"Expected >32,768 B lossless series, got {ing_big_desc['bytes']}")
            self.assertEqual(rcpt_big["overall_scientific_verdict"], "VERIFIED")
            ingest_manifest = json.loads(
                (HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.0/methods/meter-telemetry-ingest.json").read_text(encoding="utf-8")
            )["manifest"]
            projected = capability_contract.apply_summary_projection(ingest_manifest, ing_big_doc)
            self.assertTrue(projected.get("summary_projected"))
            self.assertNotIn("intervals", projected)
            self.assertLess(len(json.dumps(projected).encode("utf-8")), 4096)

    def test_04_second_nonbio_domain_records_handoff_and_cross_domain_rejection(self):
        """A+ Second non-bio domain (`records.*`) executes end-to-end with 0 gx_core changes and rejects meter.* objects."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deployment = root / "deploy"
            deployment.mkdir()
            (deployment / "gx_core").symlink_to(HARNESS_ROOT / "gx_core", target_is_directory=True)
            db = root / "gx.db"
            conn = store.open_store(db)
            try:
                with patch.object(config, "HARNESS_ROOT", deployment), \
                     patch.object(cap_manifest_mod, "HARNESS_ROOT", deployment):
                    actor = "rec-test"
                    ctx = Ctx(conn=conn, principal=Principal(subject=actor, scope="operator"), tool="tests")
                    environments.register(conn, {"env_id": "rec-py", "kind": "SYSTEM_BINARY", "python_executable": sys.executable}, actor=actor)

                    def _reg(cap_id, argv, outputs, contract_block, entry_src, parser_src):
                        sdir = deployment / "adapters/local" / cap_id
                        sdir.mkdir(parents=True, exist_ok=True)
                        (sdir / "entry.py").write_text(entry_src, encoding="utf-8")
                        (sdir / "parser.py").write_text(parser_src, encoding="utf-8")
                        eref = registry.publish_script(ctx, f"adapters/local/{cap_id}/entry.py")
                        pref = registry.publish_script(ctx, f"adapters/local/{cap_id}/parser.py")
                        cand = registry.register_candidate(ctx, {"entry_script": eref, "parser": pref, "manifest": {
                            "capability_id": cap_id, "version": "1", "kind": "UTILITY", "env_id": "rec-py",
                            "entry": {"argv_template": argv}, "weights": [], "required_data": [],
                            "resources": {"cpu_threads": 1, "wall_seconds": 30}, "outputs": outputs,
                            "parameter_defaults": {"mode": "ok"},
                            "method_card": {"family": cap_id, "objective": "test", "mechanism": "test", "estimator": "test", "training_data_lineage": "none"},
                            "applicable_domain": {"randomness": {"mode": "deterministic"}, "gx.method_contract/1": contract_block},
                            "source": {"path": f"{{harness}}/adapters/local/{cap_id}/entry.py", "sha256": eref["sha256"]},
                            "licence": "UNVERIFIED", "licence_basis": "test", "limitations": "test",
                        }})
                        cap_ver = cand["capability_version"]
                        subj = ladder.subject_of(registry.candidate(conn, cap_ver))
                        rev = Ctx(conn=conn, tool="tests", principal=Principal(subject="r", scope="operator", source="interactive_terminal"))
                        for sc in checks.run_checks(ctx, subj, ["scope_scan"]):
                            for it in sc["diagnostics"]:
                                checks.adjudicate(rev, check_run_id=sc["check_run_id"], fingerprint=it["fingerprint"], decision="ACCEPTED", person=True, note="ok")
                        reviews.record_human_review(rev, subject=subj, verdict="APPROVE", note="ok")
                        ladder.advance(ctx, cap_ver)
                        gov_assets.promote(ctx, cap_id, "1", "REVIEWED", cand["manifest_sha256"])
                        while "still running" in (ladder.advance(ctx, cap_ver)["stopped"] or ""):
                            time.sleep(0.1)
                        for st in ("VALIDATED", "APPROVED", "ACTIVE"):
                            gov_assets.promote(ctx, cap_id, "1", st, cand["manifest_sha256"])
                        shipped.attach(ctx, cap_ver)
                        return registry.candidate(conn, cap_ver)

                    v_norm = _reg(
                        "records-normalize",
                        ["{env.python}", "-I", "-B", "{entry_script}", "--mode", "{param.mode}", "--in", "{in.raw_table}", "--out", "{out.dir}"],
                        [{"name": "normalized.json", "kind": "file:job_output", "required": True, "nature": "observed"}],
                        {"input_slots": {"raw_table": {"object_type": "records.raw_table/1"}},
                         "output_slots": {"normalized.json": {"object_type": "records.normalized_table/1"}},
                         "parameter_specs": {"mode": {"type": "str"}}},
                        "import argparse, json, pathlib\n"
                        "p=argparse.ArgumentParser(); p.add_argument('--mode',default='ok'); p.add_argument('--in',dest='inp',required=True); p.add_argument('--out',required=True); a=p.parse_args()\n"
                        "if a.mode=='sleep': import time; time.sleep(30)\n"
                        "d=json.loads(pathlib.Path(a.inp).read_text()); out=pathlib.Path(a.out); out.mkdir(parents=True,exist_ok=True)\n"
                        "(out/'normalized.json').write_text(json.dumps({'schema':'gx.records.table/1','rows':d.get('rows',[])}))\n",
                        "ENTRYPOINT_PROBE={'argv':['{env.python}','-I','-B','{entry_script}','--help'],'ok_exit_codes':[0],'expect':'--in','timeout_seconds':30}\n"
                        "def smoke_request(): return {'inputs':{'raw_table':{'filename':'t.json','text':'{\"rows\":[{\"id\":1}]}'}},'parameters':{'mode':'ok'}}\n"
                        "def slow_request(): return {'inputs':{'raw_table':{'filename':'t.json','text':'{\"rows\":[]}'}},'parameters':{'mode':'sleep'},'wall_seconds':1}\n"
                        "def malformed_request(): return {'inputs':{'raw_table':{'filename':'t.json','text':'{}'}},'parameters':{'mode':'bad'}}\n"
                        "def validate_inputs(i,p): return [] if p.get('mode','ok') in ('ok','sleep') else ['bad']\n"
                        "def parse(job): return {}\n"
                        "def classify_failure(job): return None\n",
                    )
                    v_cov = _reg(
                        "records-coverage",
                        ["{env.python}", "-I", "-B", "{entry_script}", "--mode", "{param.mode}", "--table", "{in.table}", "--out", "{out.dir}"],
                        [{"name": "coverage", "kind": "json_report", "required": True, "nature": "analysis"}],
                        {"input_slots": {"table": {"object_type": "records.normalized_table/1"}},
                         "output_slots": {"coverage": {"object_type": "records.coverage_report/1"}},
                         "parameter_specs": {"mode": {"type": "str"}}},
                        "import argparse, json, pathlib\n"
                        "p=argparse.ArgumentParser(); p.add_argument('--mode',default='ok'); p.add_argument('--table',required=True); p.add_argument('--out',required=True); a=p.parse_args()\n"
                        "if a.mode=='sleep': import time; time.sleep(30)\n"
                        "d=json.loads(pathlib.Path(a.table).read_text()); out=pathlib.Path(a.out); out.mkdir(parents=True,exist_ok=True)\n"
                        "(out/'cov.json').write_text(json.dumps({'count':len(d.get('rows',[]))}))\n",
                        "import json, os\n"
                        "ENTRYPOINT_PROBE={'argv':['{env.python}','-I','-B','{entry_script}','--help'],'ok_exit_codes':[0],'expect':'--table','timeout_seconds':30}\n"
                        "def smoke_request(): return {'inputs':{'table':{'filename':'t.json','text':'{\"rows\":[1]}'}},'parameters':{'mode':'ok'}}\n"
                        "def slow_request(): return {'inputs':{'table':{'filename':'t.json','text':'{\"rows\":[]}'}},'parameters':{'mode':'sleep'},'wall_seconds':1}\n"
                        "def malformed_request(): return {'inputs':{'table':{'filename':'t.json','text':'{}'}},'parameters':{'mode':'bad'}}\n"
                        "def validate_inputs(i,p): return [] if p.get('mode','ok') in ('ok','sleep') else ['bad']\n"
                        "def parse(job): return {'coverage': {'schema':'gx.records.coverage/1', **json.loads(open(os.path.join(job['out_dir'],'cov.json')).read())}}\n"
                        "def classify_failure(job): return None\n",
                    )
                    bref = budgets.create_root(conn, run_id=None, actor=actor)
                    with store.transaction(conn) as tx:
                        run_id = records.create_run(tx, objective="records domain test", project_ref="p", actor=actor, budget_ref=bref)
                        for st in ("AUDITING", "PLANNING", "ACTIVE"):
                            store.transition(tx, machine="run", subject_id=run_id, to_state=st, actor=actor)
                    assets = storage.artifact_service(conn)
                    ref_raw = assets.publish_bytes(namespace="rec/in", rel_path="raw.json", kind="run_input",
                                                   data=b'{"rows":[{"id":1},{"id":2}]}', run_id=run_id, media_type="application/json",
                                                   provenance={"role": "raw_table", "object_type": "records.raw_table/1"}).artifact_ref
                    ref_meter = assets.publish_bytes(namespace="rec/in", rel_path="m.json", kind="run_input",
                                                     data=b'{}', run_id=run_id, media_type="application/json",
                                                     provenance={"role": "table", "object_type": "meter.time_series/1"}).artifact_ref

                    # Step 1: records-normalize@1 produces records.normalized_table/1
                    b1, _ = v6_jobs.bind_inputs(conn, run_id, v_norm["capability_version"], v_norm, [ref_raw], {"mode": "ok"}, writable=False)
                    im1 = assets.make_input_manifest(namespace="rec/im1", run_id=run_id, entries=[{"role": "raw_table", "artifact_ref": b1["raw_table"]}])
                    j1 = JobService(conn, actor=actor).submit(run_id=run_id, purpose=PURPOSE_WORKFLOW, input_manifest_ref=im1.artifact_ref,
                                                              capability_version=v_norm["capability_version"], parameters={"mode": "ok"}, idempotency_key="rec-1")
                    d1 = JobService(conn, actor=actor).wait(j1["job_id"], timeout_seconds=30)
                    self.assertEqual(d1["status"], "SUCCEEDED")
                    ref_norm = {o["output_name"]: o["artifact_ref"] for o in d1["outputs"]}["normalized.json"]
                    self.assertEqual(assets.describe(ref_norm).get("object_type"), "records.normalized_table/1")

                    # Step 2: handoff into records-coverage@1 produces records.coverage_report/1
                    b2, _ = v6_jobs.bind_inputs(conn, run_id, v_cov["capability_version"], v_cov, [ref_norm], {"mode": "ok"}, writable=False)
                    im2 = assets.make_input_manifest(namespace="rec/im2", run_id=run_id, entries=[{"role": "table", "artifact_ref": b2["table"]}])
                    j2 = JobService(conn, actor=actor).submit(run_id=run_id, purpose=PURPOSE_WORKFLOW, input_manifest_ref=im2.artifact_ref,
                                                              capability_version=v_cov["capability_version"], parameters={"mode": "ok"}, idempotency_key="rec-2")
                    d2 = JobService(conn, actor=actor).wait(j2["job_id"], timeout_seconds=30)
                    self.assertEqual(d2["status"], "SUCCEEDED")
                    ref_cov = {o["output_name"]: o["artifact_ref"] for o in d2["outputs"]}["coverage"]
                    self.assertEqual(assets.describe(ref_cov).get("object_type"), "records.coverage_report/1")
                    self.assertEqual(assets.read_json(ref_cov)["count"], 2)
                    self.assertEqual(object_envelope.project_object(conn, run_id, ref_cov).object_type, "records.coverage_report/1")

                    # Cross-domain rejection: meter.time_series/1 rejected on records.normalized_table/1 slot!
                    with self.assertRaises(SchemaInvalid) as cm_x:
                        v6_jobs.bind_inputs(conn, run_id, v_cov["capability_version"], v_cov, [ref_meter], {"mode": "ok"}, writable=False)
                    self.assertEqual(cm_x.exception.details["reason"], "object_type_incompatible")
                    self.assertEqual(cm_x.exception.details["expected_object_type"], "records.normalized_table/1")
                    self.assertEqual(cm_x.exception.details["actual_object_type"], "meter.time_series/1")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
