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
PHASE5_FINAL_COMMIT = "11888d67f83f0f3898d583f03927420c80357cd0"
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
    HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1/scripts/meter_object.py",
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
    return {
        "site_id": site,
        "unit": "kWh",
        "conditions": {"voltage_kv": 10.5, "cadence_minutes": 60},
        "window": {"start": f"{day}T00:00:00Z", "end": f"{day}T02:00:00Z", "timezone": "UTC"},
        "expected_channels": ["sub_a", "sub_b"],
        "intervals": [
            {"ts": f"{day}T00:00:00Z", "main_kwh": 100.0, "submeters": {"sub_a": 60.0, "sub_b": 38.0}},
            # True 0.0 reading on sub_b: complete, NOT missing or null!
            {"ts": f"{day}T01:00:00Z", "main_kwh": 50.0, "submeters": {"sub_a": 49.0, "sub_b": 0.0}},
        ],
    }


def _complete_positive_spec(site: str = "site-P", day: str = "2026-12-01", loss: float | None = 3.0) -> dict:
    doc = {
        "site_id": site,
        "unit": "kWh",
        "window": {"start": f"{day}T00:00:00Z", "end": f"{day}T02:00:00Z", "timezone": "UTC"},
        "expected_channels": ["sub_a", "sub_b"],
        "tolerance_kwh": 0.05,
    }
    if loss is not None:
        doc["reported_loss_kwh"] = loss
    return doc


def _run_meter_pair(root: Path, raw_doc: dict, spec_doc: dict, *, version: int = 3, run_tag: str = "m"):
    """Run real ingest@V -> balance@V via ResearchStudy and return (ingest_out, balance_out, receipt)."""
    pkg = "org.gx.meter-energy-audit@1.2.1" if version == 3 else f"org.gx.meter-energy-audit@1.{version - 1}.0"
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
        # 1) Closed-interval Stage 5.4 gx_core diff == 0 B (091e52f9..11888d67)
        core_diff = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", STAGE53_COMMIT, PHASE5_FINAL_COMMIT, "--", "gx-h/gx_core"], text=True
        )
        self.assertEqual(core_diff, "", f"Stage 5.4 MUST NOT modify gx_core:\n{core_diff[:500]}")

        # 2) All 5 Phase 5 frozen paths exist & had 0 B diff across closed Phase 5 (391abc30..11888d67)
        for fpath in PHASE5_FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Missing frozen path: {fpath}")
            listed = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", PHASE5_BASE_COMMIT, "--", fpath], text=True
            ).strip()
            self.assertTrue(listed, f"Missing at {PHASE5_BASE_COMMIT}: {fpath}")
            self.assertEqual(
                subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--exit-code", PHASE5_BASE_COMMIT, PHASE5_FINAL_COMMIT, "--", fpath]).returncode,
                0, f"Frozen path modified in closed Phase 5: {fpath}",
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
            src_scripts = HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1/scripts"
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
            self.assertEqual(bal_doc["reported_loss_kwh"], 3.0)
            self.assertEqual(bal_doc["reported_loss_source"], "meter_spec")
            self.assertIsNone(bal_doc["conflicting_reported_losses"])
            self.assertEqual(rcpt["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rcpt["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

            # A2) Dual reported_loss_kwh 4-way literal control matrix (same site & aligned 2-hour window):
            #   (1) 3.0 / 3.0 -> agree -> conserved / VERIFIED / ELIGIBLE
            raw_dual_ok = _complete_positive_raw(); raw_dual_ok["reported_loss_kwh"] = 3.0
            _, _, _, bal_33, rcpt_33 = _run_meter_pair(
                root, raw_dual_ok, _complete_positive_spec(loss=3.0), version=3, run_tag="dual_3_3"
            )
            self.assertEqual(bal_33["status"], "conserved")
            self.assertEqual(bal_33["reported_loss_kwh"], 3.0)
            self.assertEqual(bal_33["reported_loss_source"], "telemetry_series_and_meter_spec")
            self.assertIsNone(bal_33["conflicting_reported_losses"])
            self.assertEqual(bal_33["conservation_residual_kwh"], 0.0)
            self.assertEqual(rcpt_33["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rcpt_33["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

            #   (2) 3.0 / 35.0 -> conflict -> unassessable_conflicting_loss_measurements / UNASSESSED / INELIGIBLE_UNASSESSED
            raw_c1 = _complete_positive_raw(); raw_c1["reported_loss_kwh"] = 3.0
            _, _, _, bal_3_35, rcpt_3_35 = _run_meter_pair(
                root, raw_c1, _complete_positive_spec(loss=35.0), version=3, run_tag="dual_3_35"
            )
            self.assertEqual(bal_3_35["status"], "unassessable_conflicting_loss_measurements")
            self.assertIsNone(bal_3_35["reported_loss_kwh"])
            self.assertEqual(bal_3_35["reported_loss_source"], "conflicting_telemetry_and_spec")
            self.assertEqual(bal_3_35["conflicting_reported_losses"], {"telemetry_series": 3.0, "meter_spec": 35.0})
            self.assertIsNone(bal_3_35["conservation_residual_kwh"])
            self.assertEqual(rcpt_3_35["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_3_35["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")
            self.assertEqual(rcpt_3_35["consumption_eligibility"][0]["reason"], "unassessable_conflicting_loss_measurements")

            #   (3) 35.0 / 3.0 -> symmetric conflict -> unassessable_conflicting_loss_measurements / UNASSESSED
            raw_c2 = _complete_positive_raw(); raw_c2["reported_loss_kwh"] = 35.0
            _, _, _, bal_35_3, rcpt_35_3 = _run_meter_pair(
                root, raw_c2, _complete_positive_spec(loss=3.0), version=3, run_tag="dual_35_3"
            )
            self.assertEqual(bal_35_3["status"], "unassessable_conflicting_loss_measurements")
            self.assertIsNone(bal_35_3["reported_loss_kwh"])
            self.assertEqual(bal_35_3["reported_loss_source"], "conflicting_telemetry_and_spec")
            self.assertEqual(bal_35_3["conflicting_reported_losses"], {"telemetry_series": 35.0, "meter_spec": 3.0})
            self.assertEqual(rcpt_35_3["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_35_3["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            #   (4) Single-source telemetry only (3.0 / None) -> conserved / VERIFIED / ELIGIBLE
            raw_tel_only = _complete_positive_raw(); raw_tel_only["reported_loss_kwh"] = 3.0
            _, _, _, bal_t3, rcpt_t3 = _run_meter_pair(
                root, raw_tel_only, _complete_positive_spec(loss=None), version=3, run_tag="single_tel_3"
            )
            self.assertEqual(bal_t3["status"], "conserved")
            self.assertEqual(bal_t3["reported_loss_kwh"], 3.0)
            self.assertEqual(bal_t3["reported_loss_source"], "telemetry_series")
            self.assertIsNone(bal_t3["conflicting_reported_losses"])
            self.assertEqual(rcpt_t3["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rcpt_t3["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

            #   (5) R02 P1-3 Cross-site spec invariance: fixed site-P input (residual=+2.0, telemetry loss=5.0)
            #       paired with site-OTHER spec under tol=0.05 vs tol=2.5 vs extra expected_channels+loss=99.0:
            #       MUST NOT leak another site's tolerance/channels/loss into site-P! All 3 preserve site-P's
            #       computed residual (+2.0), refuse verdict (UNASSESSED / INELIGIBLE_UNASSESSED), and produce
            #       byte-identical balance.json SHA-256!
            raw_xsite = _complete_positive_raw("site-P"); raw_xsite["reported_loss_kwh"] = 5.0
            spec_other_strict = _complete_positive_spec("site-OTHER", loss=3.0)
            spec_other_strict["tolerance_kwh"] = 0.05
            spec_other_loose = _complete_positive_spec("site-OTHER", loss=3.0)
            spec_other_loose["tolerance_kwh"] = 2.5
            spec_other_extra = _complete_positive_spec("site-OTHER", loss=99.0)
            spec_other_extra["tolerance_kwh"] = 2.5
            spec_other_extra["expected_channels"] = ["sub_a", "sub_b", "sub_Z"]
            _, _, out_os, bal_os, rcpt_os = _run_meter_pair(root, raw_xsite, spec_other_strict, version=3, run_tag="other_strict")
            _, _, out_ol, bal_ol, rcpt_ol = _run_meter_pair(root, raw_xsite, spec_other_loose, version=3, run_tag="other_loose")
            _, _, out_oe, bal_oe, rcpt_oe = _run_meter_pair(root, raw_xsite, spec_other_extra, version=3, run_tag="other_extra")
            for b_doc, r_doc in ((bal_os, rcpt_os), (bal_ol, rcpt_ol), (bal_oe, rcpt_oe)):
                self.assertEqual(b_doc["status"], "unassessable_spec_site_mismatch")
                self.assertFalse(b_doc["spec_applicable"])
                self.assertIsNone(b_doc["tolerance_kwh"])
                self.assertIsNone(b_doc["tolerance_source"])
                self.assertEqual(b_doc["missing_expected_channels"], [])
                self.assertEqual(b_doc["reported_loss_kwh"], 5.0)
                self.assertEqual(b_doc["reported_loss_source"], "telemetry_series")
                self.assertEqual(b_doc["conservation_residual_kwh"], 2.0)
                self.assertEqual(r_doc["overall_scientific_verdict"], "UNASSESSED")
                self.assertEqual(r_doc["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")
                self.assertEqual(r_doc["consumption_eligibility"][0]["reason"], "unassessable_spec_site_mismatch")
                self.assertTrue(r_doc["layer1_frozen_intent"]["unattributed_spec_loss_ignored"])
            self.assertEqual(out_os["sha256"], out_ol["sha256"])
            self.assertEqual(out_os["sha256"], out_oe["sha256"])

            #   (6) R02 P1-1 Missing explicit unit (left missing vs right missing): NEVER VERIFIED!
            raw_no_unit = _complete_positive_raw(); raw_no_unit.pop("unit")
            _, ing_nu_l, out_nu_l, bal_nu_l, rcpt_nu_l = _run_meter_pair(
                root, raw_no_unit, _complete_positive_spec(), version=3, run_tag="no_unit_left"
            )
            self.assertFalse(ing_nu_l["unit_explicit"])
            self.assertEqual(bal_nu_l["status"], "unassessable_missing_unit")
            self.assertNotEqual(out_nu_l["sha256"], bal_d["sha256"])
            self.assertEqual(rcpt_nu_l["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_nu_l["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            spec_no_unit = _complete_positive_spec(); spec_no_unit.pop("unit")
            _, _, _, bal_nu_r, rcpt_nu_r = _run_meter_pair(
                root, _complete_positive_raw(), spec_no_unit, version=3, run_tag="no_unit_right"
            )
            self.assertFalse(bal_nu_r["spec_unit_explicit"])
            self.assertEqual(bal_nu_r["status"], "unassessable_missing_unit")
            self.assertEqual(rcpt_nu_r["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_nu_r["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            #   (6b) R03 P1 Idempotence of explicitness flags (`parse_meter_spec` & `parse_telemetry_series`)
            #        and real Job E2E proving serialized `parse_meter_spec(...)` NEVER upgrades missing unit/tolerance!
            import importlib.util as _ilu_r04
            _sp_mo = _ilu_r04.spec_from_file_location("_mo_r04_idem", str(METER_READER_PATHS[0]))
            _mo = _ilu_r04.module_from_spec(_sp_mo); _sp_mo.loader.exec_module(_mo)
            _clean_ser = _mo.normalize_raw_telemetry(_complete_positive_raw())
            self.assertEqual(_mo.parse_telemetry_series(_clean_ser), _clean_ser)
            self.assertTrue(_clean_ser["unit_explicit"])

            # 4-combo parse_meter_spec idempotence matrix + stale True / explicit False / non-bool rejection
            _spec_both_miss = _complete_positive_spec(); _spec_both_miss.pop("unit"); _spec_both_miss.pop("tolerance_kwh")
            _spec_unit_miss = _complete_positive_spec(); _spec_unit_miss.pop("unit")
            _spec_tol_miss = _complete_positive_spec(); _spec_tol_miss.pop("tolerance_kwh")
            _spec_both_ok = _complete_positive_spec()
            for _tag, _raw_sp, _exp_u, _exp_t, _exp_app_tol in (
                ("both_miss", _spec_both_miss, False, False, None),
                ("unit_miss", _spec_unit_miss, False, True, 0.05),
                ("tol_miss", _spec_tol_miss, True, False, None),
                ("both_ok", _spec_both_ok, True, True, 0.05),
            ):
                _once = _mo.parse_meter_spec(_raw_sp)
                _twice = _mo.parse_meter_spec(_once)
                self.assertEqual(_twice, _once, _tag)
                self.assertEqual(_once["unit_explicit"], _exp_u, _tag)
                self.assertEqual(_once["tolerance_explicit"], _exp_t, _tag)
                self.assertEqual(_mo.spec_applicability(_clean_ser, _once)["applicable_tolerance_kwh"], _exp_app_tol, _tag)
                self.assertEqual(_mo.spec_applicability(_clean_ser, _twice)["applicable_tolerance_kwh"], _exp_app_tol, _tag)

            # Stale explicit=True with missing/None value NEVER certifies explicitness; explicit=False stays False
            _sp_stale_true = _complete_positive_spec()
            _sp_stale_true["unit"] = None; _sp_stale_true["unit_explicit"] = True
            _sp_stale_true["tolerance_kwh"] = None; _sp_stale_true["tolerance_explicit"] = True
            _p_st = _mo.parse_meter_spec(_sp_stale_true)
            self.assertFalse(_p_st["unit_explicit"])
            self.assertFalse(_p_st["tolerance_explicit"])
            self.assertEqual(_mo.parse_meter_spec(_p_st), _p_st)
            _sp_exp_false = _complete_positive_spec()
            _sp_exp_false["unit_explicit"] = False; _sp_exp_false["tolerance_explicit"] = False
            _p_ef = _mo.parse_meter_spec(_sp_exp_false)
            self.assertFalse(_p_ef["unit_explicit"])
            self.assertFalse(_p_ef["tolerance_explicit"])
            self.assertEqual(_mo.parse_meter_spec(_p_ef), _p_ef)
            for _bad_key, _bad_val in (("unit_explicit", "false"), ("tolerance_explicit", "false"), ("unit_explicit", 1)):
                _bad_sp = dict(_complete_positive_spec(), **{_bad_key: _bad_val})
                with self.assertRaises(ValueError):
                    _mo.parse_meter_spec(_bad_sp)

            # parse_telemetry_series idempotence: popped unit / None unit with lingering unit_explicit=True -> False!
            _ser_pop = dict(_clean_ser); _ser_pop.pop("unit")
            self.assertTrue(_ser_pop["unit_explicit"])
            _p_ser_pop = _mo.parse_telemetry_series(_ser_pop)
            self.assertFalse(_p_ser_pop["unit_explicit"])
            self.assertEqual(_mo.parse_telemetry_series(_p_ser_pop), _p_ser_pop)

            _ser_none = dict(_clean_ser); _ser_none["unit"] = None
            _p_ser_none = _mo.parse_telemetry_series(_ser_none)
            self.assertFalse(_p_ser_none["unit_explicit"])
            self.assertEqual(_mo.parse_telemetry_series(_p_ser_none), _p_ser_none)

            _ser_false = dict(_clean_ser); _ser_false["unit_explicit"] = False
            _p_ser_false = _mo.parse_telemetry_series(_ser_false)
            self.assertFalse(_p_ser_false["unit_explicit"])
            self.assertEqual(_mo.parse_telemetry_series(_p_ser_false), _p_ser_false)

            with self.assertRaises(ValueError):
                _mo.parse_telemetry_series(dict(_clean_ser, unit_explicit="false"))

            # Real Job E2E (Case A): serialized parse_meter_spec(...) output saved as meter.spec/1 MUST stay UNASSESSED!
            _once_both = _mo.parse_meter_spec(_spec_both_miss)
            _, _, _, bal_ob, rcpt_ob = _run_meter_pair(
                root, _complete_positive_raw(), _once_both, version=3, run_tag="spec_once_both"
            )
            self.assertFalse(bal_ob["spec_unit_explicit"])
            self.assertIsNone(bal_ob["tolerance_kwh"])
            self.assertIsNone(bal_ob["tolerance_source"])
            self.assertEqual(bal_ob["status"], "unassessable_missing_unit")
            self.assertEqual(rcpt_ob["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_ob["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            _once_notol = _mo.parse_meter_spec(_spec_tol_miss)
            _, _, _, bal_ont, rcpt_ont = _run_meter_pair(
                root, _complete_positive_raw(), _once_notol, version=3, run_tag="spec_once_notol"
            )
            self.assertTrue(bal_ont["spec_unit_explicit"])
            self.assertIsNone(bal_ont["tolerance_kwh"])
            self.assertIsNone(bal_ont["tolerance_source"])
            self.assertEqual(bal_ont["status"], "unassessable_missing_applicable_spec")
            self.assertEqual(rcpt_ont["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_ont["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            #   (7) R02 P1-2 Missing entire interval row on explicit cadence_minutes=60 -> UNASSESSED,
            #       while irregular data (cadence_minutes omitted) is NOT forced to fabricate a schedule -> VERIFIED!
            raw_gap = _complete_positive_raw()
            raw_gap["intervals"].pop()
            _, ing_gap, _, bal_gap, rcpt_gap = _run_meter_pair(
                root, raw_gap, _complete_positive_spec(loss=2.0), version=3, run_tag="cadence_gap"
            )
            self.assertEqual(ing_gap["expected_interval_count"], 2)
            self.assertEqual(ing_gap["missing_interval_timestamps"], ["2026-12-01T01:00:00Z"])
            self.assertTrue(ing_gap["incomplete_interval_coverage"])
            self.assertEqual(bal_gap["status"], "unassessable_incomplete_interval_coverage")
            self.assertEqual(rcpt_gap["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_gap["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

            raw_irreg = _complete_positive_raw()
            raw_irreg["conditions"].pop("cadence_minutes")
            raw_irreg["intervals"].pop()
            _, ing_irreg, _, bal_irreg, rcpt_irreg = _run_meter_pair(
                root, raw_irreg, _complete_positive_spec(loss=2.0), version=3, run_tag="irreg_ok"
            )
            self.assertIsNone(ing_irreg["cadence_minutes"])
            self.assertEqual(ing_irreg["missing_interval_timestamps"], [])
            self.assertFalse(ing_irreg["incomplete_interval_coverage"])
            self.assertEqual(bal_irreg["status"], "conserved")
            self.assertEqual(rcpt_irreg["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rcpt_irreg["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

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

            # Direct verifier v2 structural tamper checks on the untouched 2-hour positive control:
            # untouched passes VERIFIED/ELIGIBLE; tampering window, spec_window, or object_type -> CONTRADICTED!
            class _PosCtx:
                _writable = False
                def read_json(self, ref):
                    return ing_doc if ref == "gxa_ser" else _complete_positive_spec(loss=3.0)

            def _eval_pos_doc(tag: str, doc_obj: dict) -> dict:
                p = _write_json(root / f"pos_v2_{tag}.json", doc_obj)
                sha = hashlib.sha256(p.read_bytes()).hexdigest()
                return p_mod._evaluate(
                    run_id="r", job_id="j", capability="meter-energy-balance@3",
                    staged_files={"balance.json": (p, sha)},
                    admission={"inputs": [{"role": "telemetry_series", "artifact_ref": "gxa_ser"},
                                          {"role": "meter_spec", "artifact_ref": "gxa_spec"}]},
                    ctx=_PosCtx(),
                )

            untouched_rcpt = _eval_pos_doc("untouched", bal_doc)
            self.assertEqual(untouched_rcpt["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(untouched_rcpt["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")
            for tag, field, bad_val, expected_code in (
                ("win_none", "window", None, "window_mismatch"),
                ("specwin_bad", "spec_window", {"start": "1900-01-01T12:00:00Z"}, "spec_window_mismatch"),
                ("otype_bad", "object_type", "records.X/1", "object_type_mismatch"),
                ("unitexp_bad", "unit_explicit", False, "unit_explicit_mismatch"),
                ("specapp_bad", "spec_applicable", False, "spec_applicable_mismatch"),
            ):
                mutated = dict(bal_doc)
                mutated[field] = bad_val
                tr = _eval_pos_doc(tag, mutated)
                self.assertEqual(tr["overall_scientific_verdict"], "CONTRADICTED", (tag, tr))
                self.assertEqual(tr["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_CONTRADICTED")
                self.assertEqual(tr["consumption_eligibility"][0]["reason"], "output_contradicts_frozen_inputs")
                self.assertIn(expected_code, tr["layer3_coordinate_recomputation"]["output_contradictions"])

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
                    fam, _scope([f"{fam}@2", f"{fam}@3"]), flag_overrides={"enable_formal_version_routing": True},
                )
                self.assertIsNone(err1)
                self.assertEqual(res1, f"{fam}@2")
                self.assertEqual(rec1["resolution_source"], "verified_default_route")
                # Cell 2: bare name with ONLY @3 -> refused (no_verified_default_version)
                res2, _, err2, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@3"]), flag_overrides={"enable_formal_version_routing": True},
                )
                self.assertIsNone(res2)
                self.assertEqual(err2, "no_verified_default_version")
                # Cell 3: explicit pin @3 -> @3 (explicit_pin)
                res3, _, err3, rec3 = version_routing.resolve_with_receipt(
                    f"{fam}@3", _scope([f"{fam}@2", f"{fam}@3"]), flag_overrides={"enable_formal_version_routing": True},
                )
                self.assertIsNone(err3)
                self.assertEqual(res3, f"{fam}@3")
                self.assertEqual(rec3["resolution_source"], "explicit_pin")
                # Cell 4: flag off with @1 + @2 + @3 -> @2 (verified default; NEVER quarantined @3),
                # and with @1 + @3 -> @1 (fallback; NEVER quarantined @3), plus explicit pin @1 -> @1
                res4, _, err4, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@1", f"{fam}@2", f"{fam}@3"]), flag_overrides={"enable_formal_version_routing": False},
                )
                self.assertIsNone(err4)
                self.assertEqual(res4, f"{fam}@2")
                res4b, _, err4b, _ = version_routing.resolve_with_receipt(
                    fam, _scope([f"{fam}@1", f"{fam}@3"]), flag_overrides={"enable_formal_version_routing": False},
                )
                self.assertIsNone(err4b)
                self.assertEqual(res4b, f"{fam}@1")

    def test_03_meter_v3_recipes_pack_digest_envelope_and_32kb_summary_projection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_raw_p = _write_json(root / "raw_p.json", _complete_positive_raw("site-P", "2026-12-01"))
            f_spec_p = _write_json(root / "spec_p.json", _complete_positive_spec("site-P", "2026-12-01", loss=3.0))
            f_raw_r = _write_json(root / "raw_r.json", _complete_positive_raw("site-R", "2026-12-01"))
            f_spec_r = _write_json(root / "spec_r.json", _complete_positive_spec("site-R", "2026-12-01", loss=3.0))
            # Valid canonical meter.time_series/1 JSON for both typed and untyped run_input swaps in Run 2
            import importlib.util
            sp = importlib.util.spec_from_file_location("mo", str(METER_READER_PATHS[0]))
            mo = importlib.util.module_from_spec(sp); sp.loader.exec_module(mo)
            series_r_doc = mo.normalize_raw_telemetry(_complete_positive_raw("site-R", "2026-12-01"))
            f_typed_series_r = _write_json(root / "typed_series_r.json", series_r_doc)
            f_untyped_series_r = _write_json(root / "untyped_series_r.json", series_r_doc)
            series_r_no_unit = dict(series_r_doc)
            series_r_no_unit.pop("unit")
            assert series_r_no_unit.get("unit_explicit") is True
            f_typed_series_r_nu = _write_json(root / "typed_series_r_no_unit.json", series_r_no_unit)
            f_untyped_series_r_nu = _write_json(root / "untyped_series_r_no_unit.json", series_r_no_unit)

            def _wait_all_nodes(study, expected_count: int) -> list[dict]:
                deadline = time.monotonic() + 45
                while True:
                    study.advance()
                    rows = study.conn.execute(
                        "SELECT node_id, branch_id, status, job_id, result_ref, "
                        "json_extract(spec_json, '$.capability') AS cap "
                        "FROM v6_nodes WHERE run_id=? ORDER BY rowid",
                        (study.run_id,),
                    ).fetchall()
                    if len(rows) == expected_count and all(r["status"] in ("SUCCEEDED", "REUSED", "FAILED") for r in rows):
                        return [dict(r) for r in rows]
                    self.assertLess(time.monotonic(), deadline, [dict(r) for r in rows])
                    time.sleep(0.15)

            # ---- Run 1: produce, prove real @3 same-branch reuse (1 physical Job), and save Full + Single Recipes ----
            with ResearchStudy(
                root / "recipe_run1",
                spec_updates={
                    "research_effort": "quick",
                    "workspace_budget": {"job_submissions": 60, "worker_tasks": 120, "cpu_seconds": 3600,
                                         "api_calls": 120, "tokens": 300000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4},
                    "plugins": ["org.gx.meter-energy-audit@1.2.1"],
                    "capabilities": ["meter-telemetry-ingest@3", "meter-energy-balance@3"],
                    "input_files": [
                        {"role": "raw_telemetry", "path": str(f_raw_p), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "meter_spec", "path": str(f_spec_p), "media_type": "application/json", "object_type": "meter.spec/1"},
                    ],
                },
            ) as s1:
                run1_id = s1.run_id
                brief1 = s1.brief(s1.lead)
                mats1 = {m["role"]: m["artifact_ref"] for m in brief1["materials"]}
                # 1) Run ingest@3 + TWO identical balance@3 nodes on the same branch -> proves REAL @3 deterministic reuse!
                s1.call(s1.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run site-P pipeline plus identical balance@3 node for real reuse check.",
                    "evidence_refs": [mats1["raw_telemetry"], mats1["meter_spec"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:p", "hypothesis": "Site P balance",
                         "budget_limits": {"job_submissions": 6, "cpu_seconds": 600}},
                        {"op": "add_node", "branch": "local:p", "node": "local:ingest_p",
                         "capability": "meter-telemetry-ingest@3", "inputs": [mats1["raw_telemetry"]], "parameters": {},
                         "depends_on": [], "question": "Ingest site P"},
                        {"op": "add_node", "branch": "local:p", "node": "local:balance_p1",
                         "capability": "meter-energy-balance@3", "inputs": ["local:ingest_p", mats1["meter_spec"]], "parameters": {},
                         "depends_on": ["local:ingest_p"], "question": "Balance site P (first)"},
                        {"op": "add_node", "branch": "local:p", "node": "local:balance_p2",
                         "capability": "meter-energy-balance@3", "inputs": ["local:ingest_p", mats1["meter_spec"]], "parameters": {},
                         "depends_on": ["local:ingest_p"], "question": "Balance site P (identical reuse check)"},
                    ],
                }}, "dec-p")
                r1_rows = _wait_all_nodes(s1, 3)
                n_ingest, n_bal1, n_bal2 = r1_rows[0], r1_rows[1], r1_rows[2]
                self.assertEqual(n_ingest["status"], "SUCCEEDED")
                self.assertEqual(n_bal1["status"], "SUCCEEDED")
                self.assertEqual(n_bal2["status"], "REUSED", n_bal2)
                self.assertEqual(n_bal1["job_id"], n_bal2["job_id"], "Identical @3 balance nodes on same branch must share 1 physical Job")
                bal1_ident = json.loads(s1.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (n_bal1["node_id"],)).fetchone()[0])
                self.assertEqual(bal1_ident["randomness"], [{"mode": "deterministic"}], bal1_ident)
                self.assertEqual(bal1_ident.get("private_branch"), n_bal1["branch_id"])
                self.assertIn("observation_inputs", bal1_ident)
                series_p_ref = n_ingest["result_ref"]

                # 2) Save Full-graph Recipe (`ingest@3 -> balance@3`) and verify promoted object_type on slice
                full_card = v6_recipes.save(s1.conn, s1.run_id, {
                    "recipe_id": "meter-full-v3", "version": "1", "title": "Full Meter v3",
                    "nodes": [{"slot": "ingest", "node_id": n_ingest["node_id"]}, {"slot": "balance", "node_id": n_bal1["node_id"]}],
                    "inputs": [{"name": "raw_telemetry", "artifact_ref": mats1["raw_telemetry"]},
                               {"name": "meter_spec", "artifact_ref": mats1["meter_spec"]}],
                })
                full_def = json.loads(s1.conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (full_card["reference"],)).fetchone()[0])
                self.assertEqual(full_def["inputs"]["raw_telemetry"]["object_type"], "meter.raw_telemetry/1")
                self.assertEqual(full_def["inputs"]["meter_spec"]["object_type"], "meter.spec/1")
                ing_step = next(st for st in full_def["steps"] if st["slot"] == "ingest")
                self.assertEqual(ing_step["outputs"][0]["object_type"], "meter.time_series/1")
                sliced = recipe_views.slice_recipe(full_def, full_card["digest"], ["balance"], reference=full_card["reference"])
                self.assertEqual(list(sliced["promoted_external_inputs"].values())[0]["object_type"], "meter.time_series/1")

                # 3) Run standalone balance node on published series_p_ref and save Single-step Recipe
                lead1b = s1.next_actor("run")
                s1.call(lead1b, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run standalone balance step on published series_p_ref.",
                    "evidence_refs": [mats1["raw_telemetry"], mats1["meter_spec"], series_p_ref],
                    "ops": [
                        {"op": "open_branch", "branch": "local:standalone", "hypothesis": "Standalone balance step",
                         "budget_limits": {"job_submissions": 3, "cpu_seconds": 300}},
                        {"op": "add_node", "branch": "local:standalone", "node": "local:bal_only",
                         "capability": "meter-energy-balance@3", "inputs": [series_p_ref, mats1["meter_spec"]],
                         "parameters": {}, "depends_on": [], "question": "Standalone balance on typed series"},
                    ],
                }}, "dec-standalone")
                r1_srows = _wait_all_nodes(s1, 4)
                n_bal_only = r1_srows[3]["node_id"]
                single_card = v6_recipes.save(s1.conn, s1.run_id, {
                    "recipe_id": "meter-bal-single-v3", "version": "1", "title": "Single Balance v3",
                    "nodes": [{"slot": "balance", "node_id": n_bal_only}],
                    "inputs": [{"name": "telemetry_series", "artifact_ref": series_p_ref},
                               {"name": "meter_spec", "artifact_ref": mats1["meter_spec"]}],
                })
                single_def = json.loads(s1.conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (single_card["reference"],)).fetchone()[0])
                self.assertEqual(single_def["inputs"]["telemetry_series"]["object_type"], "meter.time_series/1")
                # Close Run 1 cleanly so Run 2 can open in the same GX workspace DB and reuse Run 1's saved recipes natively!
                lead1c = s1.next_actor("run")
                s1.call(lead1c, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run 1 recipes saved cleanly.",
                    "evidence_refs": [mats1["raw_telemetry"], mats1["meter_spec"], series_p_ref],
                    "ops": [{"op": "close_run", "reason": "Run 1 complete.", "claim_refs": [], "unresolved": []}],
                }}, "dec-r1-close")
                s1.advance()
                shared_state_dir = s1.state

            # ---- Run 2 (brand-new Run in the SAME GX state DB -> natively reads Run 1's saved recipes!): ----
            #      Instantiate, submit via gx_decide_revision, settle & verify BOTH Full-graph Recipe AND
            #      Single-step Recipe across all 4 valid sources + wrong-type rejection!
            from contextlib import closing
            from types import SimpleNamespace
            from gx_core.native_release import native_state
            from gx_core.p0.roots import Roots

            class _SecondRunInSharedState(ResearchStudy):
                def __init__(self, directory, *, state_dir: Path, run_key: str, spec_updates: dict):
                    super().__init__(directory, spec_updates=spec_updates)
                    self.state = state_dir
                    self._run_key = run_key
                    self._started_run_id = None

                def _start_goal(self):
                    run_budget = {"job_submissions": 30, "worker_tasks": 48, "cpu_seconds": 2400,
                                  "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}
                    ws_budget = {"job_submissions": 60, "worker_tasks": 120, "cpu_seconds": 3600,
                                 "api_calls": 120, "tokens": 300000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4}
                    spec = {"run_budget": run_budget, "workspace_budget": ws_budget, "turn_token_budget": 1000,
                            **self.spec_updates}
                    cfg = self.directory / "goal.json"
                    cfg.write_text(json.dumps(spec), encoding="utf-8")
                    cmd = [sys.executable, "-B", str(REPO_ROOT / "bin/gx-p0"), "research", "--state", str(self.state),
                           "--goal", "What can be concluded from the provided public archives?", "--goal-config", str(cfg),
                           "--run-key", self._run_key, "--timeout", "0.001"]
                    import os
                    res = subprocess.run(cmd, env={**os.environ, "GX_CODEX_OFFLINE": "1"},
                                         text=True, capture_output=True, timeout=30)
                    if res.returncode not in {0, 75} or not res.stdout.strip():
                        raise AssertionError(f"run2 research failed ({res.returncode}): {res.stderr} {res.stdout}")
                    out_doc = json.loads(res.stdout)
                    if out_doc.get("goal_status") != "OPEN":
                        raise AssertionError(f"run2 goal not OPEN: {out_doc}")
                    self._started_run_id = out_doc["run_id"]

                def __enter__(self):
                    self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                    try:
                        self._start_goal()
                        self.stack.enter_context(native_state(self.state))
                        self.conn = self.stack.enter_context(closing(store.open_store(self.state / "gx.db")))
                        self.run_id = self._started_run_id
                        info = self.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
                        self.materials = [f["artifact_ref"] for f in json.loads(info[0])["files"]]
                        self.stack.enter_context(patch("gx_core.p0.roots.tempfile.gettempdir", return_value=str(self.directory)))
                        self.roots = Roots(self.conn, run_id=self.run_id, cwd=self.state, token_budget=10)
                        self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=1)))
                        self.lead = self.next_actor("run")
                        return self
                    except BaseException:
                        self.stack.close()
                        raise

            with _SecondRunInSharedState(
                root / "recipe_run2",
                state_dir=shared_state_dir,
                run_key="recipe-run2-site-r",
                spec_updates={
                    "research_effort": "quick",
                    "plugins": ["org.gx.meter-energy-audit@1.2.1"],
                    "capabilities": ["meter-telemetry-ingest@3", "meter-energy-balance@3"],
                    "input_files": [
                        {"role": "raw_r", "path": str(f_raw_r), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "spec_r", "path": str(f_spec_r), "media_type": "application/json", "object_type": "meter.spec/1"},
                        {"role": "typed_series_r", "path": str(f_typed_series_r), "media_type": "application/json", "object_type": "meter.time_series/1"},
                        {"role": "untyped_series_r", "path": str(f_untyped_series_r), "media_type": "application/json"},
                        {"role": "typed_series_r_no_unit", "path": str(f_typed_series_r_nu), "media_type": "application/json", "object_type": "meter.time_series/1"},
                        {"role": "untyped_series_r_no_unit", "path": str(f_untyped_series_r_nu), "media_type": "application/json"},
                    ],
                },
            ) as s2:
                self.assertNotEqual(s2.run_id, run1_id)
                brief2 = s2.brief(s2.lead)
                mats2 = {m["role"]: m["artifact_ref"] for m in brief2["materials"]}

                def _rcpt_for(job_id: str) -> dict:
                    rref = s2.conn.execute(
                        "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (job_id,)
                    ).fetchone()[0]
                    return ArtifactService(s2.conn).read_json(rref)

                # (A) Full-graph Recipe (`meter-full-v3@1`) instantiated, submitted, settled & verified on new site-R!
                inst_full = v6_recipes.instantiate(s2.conn, s2.run_id, {
                    "recipe": full_card["reference"], "digest": full_card["digest"],
                    "branch": "local:r_full", "prefix": "rf",
                    "inputs": {"raw_telemetry": mats2["raw_r"], "meter_spec": mats2["spec_r"]},
                })
                self.assertEqual(len(inst_full["ops"]), 2)
                dec_full = s2.call(s2.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Run full-graph v3 recipe on new site-R.",
                    "evidence_refs": [mats2["raw_r"], mats2["spec_r"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:r_full", "hypothesis": "Full-graph recipe on site-R",
                         "budget_limits": {"job_submissions": 6, "cpu_seconds": 600}},
                        *inst_full["ops"],
                    ],
                }}, "dec-r-full")
                self.assertEqual(dec_full.get("task_status"), "ACCEPTED", dec_full)
                r2_full = _wait_all_nodes(s2, 2)
                r2_ing = next(r for r in r2_full if r["cap"] == "meter-telemetry-ingest@3")
                r2_bal = next(r for r in r2_full if r["cap"] == "meter-energy-balance@3")
                ing_r_ref = r2_ing["result_ref"]
                bal_full_ref = r2_bal["result_ref"]
                self.assertEqual(r2_ing["status"], "SUCCEEDED")
                self.assertEqual(r2_bal["status"], "SUCCEEDED")
                self.assertEqual(_rcpt_for(r2_bal["job_id"])["overall_scientific_verdict"], "VERIFIED")
                env_full_bal = object_envelope.project_object(s2.conn, s2.run_id, bal_full_ref)
                self.assertEqual(env_full_bal.object_type, "meter.balance_report/1")
                self.assertEqual({e["ref"] for e in env_full_bal.input_edges}, {ing_r_ref, mats2["spec_r"]})
                env_full_ing = object_envelope.project_object(s2.conn, s2.run_id, ing_r_ref)
                self.assertEqual([e["ref"] for e in env_full_ing.input_edges], [mats2["raw_r"]])

                # Produce derived_transform via `from gx_meter_entity import meter_object` inside Run 2
                lead2b = s2.next_actor("run")
                xf_res = s2.call(lead2b, "gx_python_transform", {
                    "inputs": [mats2["raw_r"]],
                    "input_roles": {"raw": mats2["raw_r"]},
                    "code": (
                        "import json\n"
                        "from gx_meter_entity import meter_object\n"
                        "raw = json.load(open(INPUT_BY_ROLE['raw']['path']))\n"
                        "series = meter_object.normalize_raw_telemetry(raw)\n"
                        "json.dump(series, open(OUTPUT_PATH, 'w'), indent=2, sort_keys=True)\n"
                    ),
                    "output_filename": "series_r_from_pack.json",
                    "output_object_type": "meter.time_series/1",
                }, "xf-pack-r2")
                xf_ref = xf_res["artifact_ref"]
                xf_prov = json.loads(s2.conn.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (xf_ref,)).fetchone()[0])
                rpd = xf_prov.get("reader_package_digests") or {}
                self.assertIn("pack:gx_meter_entity", rpd, xf_prov)
                self.assertEqual(len(rpd["pack:gx_meter_entity"]), 64)

                # (B) Single-step Recipe (`meter-bal-single-v3@1`) instantiated, SUBMITTED, SETTLED & VERIFIED across ALL 4 valid sources!
                inst_job = v6_recipes.instantiate(s2.conn, s2.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_job", "prefix": "rj",
                    "inputs": {"telemetry_series": ing_r_ref, "meter_spec": mats2["spec_r"]},
                })
                self.assertFalse(any("object_type_" in n.get("note", "") for n in inst_job.get("slot_compatibility_notes", ())))

                inst_xf = v6_recipes.instantiate(s2.conn, s2.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_xf", "prefix": "rxf",
                    "inputs": {"telemetry_series": xf_ref, "meter_spec": mats2["spec_r"]},
                })
                self.assertTrue(any("object_type_self_declared_unverified" in n.get("note", "") for n in inst_xf.get("slot_compatibility_notes", ())))

                inst_typed_in = v6_recipes.instantiate(s2.conn, s2.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_tin", "prefix": "rtin",
                    "inputs": {"telemetry_series": mats2["typed_series_r"], "meter_spec": mats2["spec_r"]},
                })
                self.assertFalse(any("object_type_unverified" in n.get("note", "") for n in inst_typed_in.get("slot_compatibility_notes", ())))

                inst_u = v6_recipes.instantiate(s2.conn, s2.run_id, {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_u", "prefix": "ru",
                    "inputs": {"telemetry_series": mats2["untyped_series_r"], "meter_spec": mats2["spec_r"]},
                })
                self.assertTrue(any("object_type_unverified" in n.get("note", "") for n in inst_u.get("slot_compatibility_notes", ())))

                dec_4src = s2.call(lead2b, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Submit single-step balance recipe across all 4 valid input sources in Run 2.",
                    "evidence_refs": [mats2["raw_r"], mats2["spec_r"], ing_r_ref, xf_ref, mats2["typed_series_r"], mats2["untyped_series_r"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:r_job", "hypothesis": "Single-step from job_output",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_job["ops"],
                        {"op": "open_branch", "branch": "local:r_xf", "hypothesis": "Single-step from derived_transform",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_xf["ops"],
                        {"op": "open_branch", "branch": "local:r_tin", "hypothesis": "Single-step from typed run_input",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_typed_in["ops"],
                        {"op": "open_branch", "branch": "local:r_u", "hypothesis": "Single-step from untyped run_input",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_u["ops"],
                    ],
                }}, "dec-r-4src")
                self.assertEqual(dec_4src.get("task_status"), "ACCEPTED", dec_4src)
                r2_all = _wait_all_nodes(s2, 6)
                for row_n, expected_parent in zip(
                    r2_all[2:6],
                    (ing_r_ref, xf_ref, mats2["typed_series_r"], mats2["untyped_series_r"]),
                ):
                    self.assertIn(row_n["status"], ("SUCCEEDED", "REUSED"), row_n)
                    self.assertEqual(_rcpt_for(row_n["job_id"])["overall_scientific_verdict"], "VERIFIED")
                    env_n = object_envelope.project_object(s2.conn, s2.run_id, row_n["result_ref"])
                    self.assertEqual(env_n.object_type, "meter.balance_report/1")
                    self.assertEqual({e["ref"] for e in env_n.input_edges}, {expected_parent, mats2["spec_r"]})

                # Transitive ObjectEnvelope walk on derived_transform branch: bal_xf -> xf_ref -> raw_r!
                env_xf = object_envelope.project_object(s2.conn, s2.run_id, xf_ref)
                self.assertEqual(env_xf.producer["kind"], "derived_transform")
                self.assertEqual([e["ref"] for e in env_xf.input_edges], [mats2["raw_r"]])
                self.assertTrue(any(c.get("job_id") == r2_all[3]["job_id"] for c in env_xf.consumers))

                # (C) R03 P1 Part B: Missing `unit` with lingering `unit_explicit=True` across derived_transform,
                #     typed run_input, and untyped run_input instantiated via formal `gx_instantiate_recipe`
                #     MUST settle as `unassessable_missing_unit` -> UNASSESSED / INELIGIBLE_UNASSESSED!
                lead2c = s2.next_actor("run")
                xf_nu_res = s2.call(lead2c, "gx_python_transform", {
                    "inputs": [mats2["raw_r"]],
                    "input_roles": {"raw": mats2["raw_r"]},
                    "code": (
                        "import json\n"
                        "from gx_meter_entity import meter_object\n"
                        "raw = json.load(open(INPUT_BY_ROLE['raw']['path']))\n"
                        "series = meter_object.normalize_raw_telemetry(raw)\n"
                        "series.pop('unit')\n"
                        "assert series.get('unit_explicit') is True\n"
                        "json.dump(series, open(OUTPUT_PATH, 'w'), indent=2, sort_keys=True)\n"
                    ),
                    "output_filename": "series_r_no_unit_from_pack.json",
                    "output_object_type": "meter.time_series/1",
                }, "xf-pack-r2-nounit")
                xf_nu_ref = xf_nu_res["artifact_ref"]

                inst_xf_nu = s2.call(lead2c, "gx_instantiate_recipe", {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_xf_nu", "prefix": "rxfnu",
                    "inputs": {"telemetry_series": xf_nu_ref, "meter_spec": mats2["spec_r"]},
                }, "inst-xf-nu")
                inst_tin_nu = s2.call(lead2c, "gx_instantiate_recipe", {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_tin_nu", "prefix": "rtinnu",
                    "inputs": {"telemetry_series": mats2["typed_series_r_no_unit"], "meter_spec": mats2["spec_r"]},
                }, "inst-tin-nu")
                inst_u_nu = s2.call(lead2c, "gx_instantiate_recipe", {
                    "recipe": single_card["reference"], "digest": single_card["digest"],
                    "branch": "local:r_u_nu", "prefix": "runu",
                    "inputs": {"telemetry_series": mats2["untyped_series_r_no_unit"], "meter_spec": mats2["spec_r"]},
                }, "inst-u-nu")
                dec_3nu = s2.call(lead2c, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Verify missing-unit series with stale unit_explicit=True stays UNASSESSED across all 3 Run-2 sources.",
                    "evidence_refs": [mats2["spec_r"], xf_nu_ref, mats2["typed_series_r_no_unit"], mats2["untyped_series_r_no_unit"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:r_xf_nu", "hypothesis": "Missing-unit derived_transform",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_xf_nu["ops"],
                        {"op": "open_branch", "branch": "local:r_tin_nu", "hypothesis": "Missing-unit typed run_input",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_tin_nu["ops"],
                        {"op": "open_branch", "branch": "local:r_u_nu", "hypothesis": "Missing-unit untyped run_input",
                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                        *inst_u_nu["ops"],
                    ],
                }}, "dec-r-3nu")
                self.assertEqual(dec_3nu.get("task_status"), "ACCEPTED", dec_3nu)
                r2_with_nu = _wait_all_nodes(s2, 9)
                art_svc2 = ArtifactService(s2.conn)
                for row_nu, src_label in zip(
                    r2_with_nu[6:9],
                    ("derived_transform_no_unit", "typed_run_input_no_unit", "untyped_run_input_no_unit"),
                ):
                    self.assertIn(row_nu["status"], ("SUCCEEDED", "REUSED"), (src_label, row_nu))
                    bal_nu_doc = art_svc2.read_json(row_nu["result_ref"])
                    rcpt_nu_doc = _rcpt_for(row_nu["job_id"])
                    self.assertFalse(bal_nu_doc["unit_explicit"], (src_label, bal_nu_doc))
                    self.assertEqual(bal_nu_doc["status"], "unassessable_missing_unit", (src_label, bal_nu_doc))
                    self.assertEqual(rcpt_nu_doc["overall_scientific_verdict"], "UNASSESSED", (src_label, rcpt_nu_doc))
                    self.assertEqual(
                        rcpt_nu_doc["consumption_eligibility"][0]["eligibility_status"],
                        "INELIGIBLE_UNASSESSED",
                        (src_label, rcpt_nu_doc),
                    )

                # (D) Wrong-type run_input (meter.raw_telemetry/1) -> SchemaInvalid with expected/actual object_type
                with self.assertRaises(SchemaInvalid) as cm_bad:
                    v6_recipes.instantiate(s2.conn, s2.run_id, {
                        "recipe": single_card["reference"], "digest": single_card["digest"],
                        "branch": "local:r_bad", "prefix": "rb",
                        "inputs": {"telemetry_series": mats2["raw_r"], "meter_spec": mats2["spec_r"]},
                    })
                self.assertEqual(cm_bad.exception.details.get("reason"), "input_contract_mismatch")
                self.assertEqual(cm_bad.exception.details.get("expected_object_type"), "meter.time_series/1")
                self.assertEqual(cm_bad.exception.details.get("actual_object_type"), "meter.raw_telemetry/1")

            # 5) >32,768 B lossless telemetry_series.json boundary + declarative summary_projection
            big_raw = _complete_positive_raw("site-BIG", "2026-12-01")
            big_raw["conditions"]["cadence_minutes"] = 1
            big_raw["window"]["end"] = "2026-12-01T06:40:00Z"
            big_raw["intervals"] = [
                {"ts": f"2026-12-01T{i // 60:02d}:{i % 60:02d}:00Z", "main_kwh": 1.0,
                 "submeters": {"sub_a": 0.6, "sub_b": 0.38}}
                for i in range(400)
            ]
            big_spec = _complete_positive_spec("site-BIG", "2026-12-01", loss=8.0)
            big_spec["window"]["end"] = "2026-12-01T06:40:00Z"
            ing_big_desc, ing_big_doc, _, _, rcpt_big = _run_meter_pair(
                root, big_raw, big_spec, version=3, run_tag="big32k"
            )
            self.assertGreater(ing_big_desc["bytes"], 32_768, f"Expected >32,768 B lossless series, got {ing_big_desc['bytes']}")
            self.assertEqual(rcpt_big["overall_scientific_verdict"], "VERIFIED")
            ingest_manifest = json.loads(
                (HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1/methods/meter-telemetry-ingest.json").read_text(encoding="utf-8")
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
                            "method_card": {"family": cap_id, "objective": "test", "mechanism": "test", "estimator": "test", "training_data_lineage": "none",
                                            "applicable_domain": {"randomness": {"mode": "deterministic"}}},
                            "applicable_domain": {"gx.method_contract/1": contract_block},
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
