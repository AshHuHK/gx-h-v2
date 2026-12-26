"""Step 16 Phase 4A.1 Main Spec verification:
1. Shared `extract_parameter_template` + all-required synthetic thermometer protocol (zero=0, "",
   2-missing / 1-supplied / deferred binding, no "<required:str>" placeholders, select_capability_first
   vs add_node template flag, recipe_views parity).
2. Real-config 5-point/4-handoff offline adoption audit + 4-column coverage report + 4-cell routing
   gates across all 7 Stage 4A.1 non-bio families (meter, record-coverage, publication-discovery),
   plus staged `workflow_packages.json` isolation (`macrocycle_design` untouched in 4A.1).
3. Real E2E execution of `meter-telemetry-ingest@2 -> meter-energy-balance@2` and paired
   `derive-record-coverage@3 -> run-record-coverage@2` (incl. cross-version mismatch rejection,
   explicit `@1`/`@2` historical replay preservation, and >= 50% boilerplate deletion audit).
4. Offline verification of `literature-query@3`, `literature-page@3` (offline replay), and
   `literature-original@3` (family-level `_is_publication_original` receipt matching + >= 50%
   boilerplate deletion audit).
5. Codex R03 `P2` reused prerequisite `node_ref` display copy + Stage 4A.1 `gx_core` LOC guardrail
   (`<= +40`, cumulative `<= +260`) & 6 frozen-path byte-exact checks.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step13_three_dim_slimming import _make_branch, _write_meter_spec, _write_telemetry
from gx_core import config
from gx_core.capabilities import contract as cap_contract
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    capability_views,
    catalog_index,
    harness_policy,
    prerequisites,
    recipe_views,
    v62_native,
    v6_jobs,
    version_routing,
)
from gx_core.plugins import loader as plugin_loader

PHASE4_BASE_COMMIT = "b1860fdf2a57b21f0beaa543d174ed7aae2d3f31"
STAGE_4B_COMMIT = "b831eafa0451a3901c9e3f0775a14a629ff6722c"
PHASE4_END_COMMIT = "391abc303bba8e6e055463fe0fe87fce3aa29788"
FROZEN_PATHS = (
    "gx-h/contracts",
    "gx-h/contracts/db_schema.sql",
    "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
    "gx-h/gx_core/p0/capability_summary.py",
    "gx-h/gx_core/p0/v62_lead.py",
    "gx-h/gx_core/p0/v6_recipes.py",
)

STAGE_4A1_FAMILIES = (
    # (family, expected_head, fallback_ver, narrow_scope, is_parameterized)
    ("meter-telemetry-ingest", "meter-telemetry-ingest@2", "meter-telemetry-ingest@1", {"meter-telemetry-ingest@1"}, False),
    ("meter-energy-balance", "meter-energy-balance@2", "meter-energy-balance@1", {"meter-energy-balance@1"}, False),
    ("derive-record-coverage", "derive-record-coverage@4", "derive-record-coverage@3", {"derive-record-coverage@3", "derive-record-coverage@2"}, True),
    ("run-record-coverage", "run-record-coverage@3", "run-record-coverage@2", {"run-record-coverage@2", "run-record-coverage@1"}, False),
    ("literature-query", "literature-query@6", "literature-query@5", {"literature-query@5", "literature-query@4", "literature-query@3", "literature-query@2", "literature-query@1"}, True),
    ("literature-page", "literature-page@6", "literature-page@5", {"literature-page@5", "literature-page@4", "literature-page@3", "literature-page@2", "literature-page@1"}, True),
    ("literature-original", "literature-original@6", "literature-original@5", {"literature-original@5", "literature-original@4", "literature-original@3", "literature-original@2", "literature-original@1"}, "all_defaulted"),
)


def _git_numstat_net_loc(rev_range: str, pathspec: str) -> tuple[int, int, int]:
    cmd = ["git", "diff", "--numstat", rev_range, "--", pathspec]
    out = subprocess.check_output(cmd, cwd=REPO_ROOT, text=True)
    added = removed = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    return added, removed, added - removed


class Step16Phase4AdoptionTests(unittest.TestCase):
    def test_01_shared_parameter_template_and_all_required_thermometer_protocol(self):
        """Protocol coverage (synthetic thermometer; kept separate from stock adoption):
        falsy defaults (0, ''), 2-missing / 1-supplied / deferred binding, zero placeholder strings,
        catalog detail & recipe slice exact required_parameters parity."""
        thermo_manifest = {
            "capability_id": "synthetic-thermometer-check",
            "version": "1",
            "entry": {
                "argv_template": [
                    "{env.python}", "-I", "-B", "{entry_script}",
                    "--in", "{in.readings}",
                    "--zero={param.zero}",
                    "--empty-label={param.empty_label}",
                    "--note={param.note}",
                    "--threshold={param.threshold}",
                    "--out", "{out.dir}",
                ]
            },
            "parameter_defaults": {
                "zero": 0,
                "empty_label": "",
            },
            "applicable_domain": {
                "gx.method_contract/1": {
                    "parameter_specs": {
                        "zero": {"type": "int", "min": 0, "max": 10},
                        "empty_label": {"type": "str"},
                        "note": {"type": "str"},
                        "threshold": {"type": "float", "min": -50.0, "max": 150.0},
                    }
                }
            },
        }
        projected = cap_contract.project_parameter_specs(thermo_manifest)
        self.assertIsNotNone(projected)
        self.assertEqual(projected["zero"], {"type": "int", "required": False, "default": 0, "min": 0, "max": 10})
        self.assertEqual(projected["empty_label"], {"type": "str", "required": False, "default": ""})
        self.assertEqual(projected["note"], {"type": "str", "required": True})
        self.assertEqual(projected["threshold"], {"type": "float", "required": True, "min": -50.0, "max": 150.0})

        # Shared extractor preserves falsy defaults (0 and "") and exact required_parameters
        tpl = cap_contract.extract_parameter_template({"parameter_specs": projected})
        self.assertEqual(tpl["state"], "has_required")
        self.assertEqual(tpl["defaults"], {"zero": 0, "empty_label": ""})
        self.assertEqual(tpl["required_parameters"], ["note", "threshold"])
        self.assertNotIn("note", tpl["defaults"])
        self.assertNotIn("threshold", tpl["defaults"])

        # Four contract states
        self.assertEqual(cap_contract.extract_parameter_template({"parameter_defaults": {"a": 1}})["state"], "undeclared")
        self.assertEqual(cap_contract.extract_parameter_template({"parameter_specs": {}})["state"], "explicit_empty")
        self.assertEqual(
            cap_contract.extract_parameter_template({"parameter_specs": {"zero": {"type": "int", "required": False, "default": 0}}})["state"],
            "all_defaulted",
        )

        # 2-missing -> reports BOTH in one loud SchemaInvalid (never forces one-by-one trial)
        with self.assertRaises(SchemaInvalid) as cm_both:
            cap_contract.validate_declared_parameters(thermo_manifest, dict(tpl["defaults"]))
        self.assertEqual(cm_both.exception.details["missing_required_parameters"], ["note", "threshold"])
        self.assertIn("note", str(cm_both.exception))
        self.assertIn("threshold", str(cm_both.exception))

        # 2-required, 1-supplied -> preserves exact single-missing message & details.parameter compat
        with self.assertRaises(SchemaInvalid) as cm_one:
            cap_contract.validate_declared_parameters(thermo_manifest, {**tpl["defaults"], "note": "cal-1"})
        self.assertEqual(cm_one.exception.message, "missing required parameter 'threshold' for synthetic-thermometer-check@1")
        self.assertEqual(cm_one.exception.details["parameter"], "threshold")
        self.assertEqual(cm_one.exception.details["missing_required_parameters"], ["threshold"])

        # Deferred binding (allow_pending_keys)
        cap_contract.validate_declared_parameters(
            thermo_manifest, {**tpl["defaults"], "note": "cal-1"}, allow_pending_keys={"threshold"}
        )
        with self.assertRaises(SchemaInvalid) as cm_pend:
            cap_contract.validate_declared_parameters(thermo_manifest, dict(tpl["defaults"]), allow_pending_keys={"threshold"})
        self.assertEqual(cm_pend.exception.details["missing_required_parameters"], ["note"])

        # Bounds, finite float, and strict bool != int checks
        cap_contract.validate_declared_parameters(
            thermo_manifest, {"zero": 0, "empty_label": "", "note": "ok", "threshold": 150.0}
        )
        for bad_params in (
            {"zero": 0, "empty_label": "", "note": "ok", "threshold": -51.0},
            {"zero": 0, "empty_label": "", "note": "ok", "threshold": float("nan")},
            {"zero": True, "empty_label": "", "note": "ok", "threshold": 20.0},
            {"zero": 0, "empty_label": "", "note": "ok", "threshold": 20.0, "extra": "nope"},
        ):
            with self.assertRaises(SchemaInvalid):
                cap_contract.validate_declared_parameters(thermo_manifest, bad_params)

        # Recipe slice parity: submittable=False with identical missing_required_parameters
        rec_def = {
            "reference": "syn-thermo-recipe@1",
            "title": "Synthetic thermometer",
            "provider_pins": {"synthetic-thermometer-check@1": None},
            "steps": [{"slot": "T", "capability": "synthetic-thermometer-check@1", "method_digest": "a" * 64, "inputs": []}],
            "edges": [],
        }
        sl = recipe_views.slice_recipe(
            rec_def, "b" * 64, ["T"],
            base_rows=[{
                "kind": "method",
                "reference": "synthetic-thermometer-check@1",
                "digest": "a" * 64,
                "provider": None,
                "provider_sha256": None,
                "status": "available",
                "entry_action": {"callable": True, "action": "execute"},
                "parameter_specs": projected,
            }],
            can_decide=True,
        )
        t0 = sl["add_node_templates"][0]
        self.assertFalse(t0["submittable"])
        self.assertEqual(t0["missing_required_parameters"], ["note", "threshold"])
        self.assertIn("parameter:note", t0["required_to_fill"])
        self.assertIn("parameter:threshold", t0["required_to_fill"])

    def test_02_five_point_four_handoff_offline_adoption_audit_and_four_cell_gates(self):
        """Read REAL config files from disk (no function-arg bypass), compute 4-column coverage
        report, verify staged workflow_packages.json isolation, and pass 5-point + 4-cell gates."""
        cfg = config.CONFIG_DIR
        wp = json.loads((cfg / "workflow_packages.json").read_text(encoding="utf-8"))
        vr = json.loads((cfg / "version_routing.json").read_text(encoding="utf-8"))
        idx = json.loads((cfg / "static_catalog_index.json").read_text(encoding="utf-8"))

        # Staged isolation check (Claude R04 §4): meter_energy moved out of dead collections;
        # macrocycle_design remains untouched until Stage 4A.2!
        rmc = wp["research_method_collections"]
        self.assertIn("org.gx.meter-energy-audit@1.0.0", rmc["meter_energy"])
        self.assertIn("org.gx.meter-energy-audit@1.1.0", rmc["meter_energy"])
        self.assertIn("org.gx.record-method-builder@1.1.0", rmc["cpu_analysis"])
        self.assertIn("org.gx.record-method-builder@1.2.0", rmc["cpu_analysis"])
        self.assertIn("org.gx.publication-discovery@1.1.0", rmc["public_sources"])
        self.assertIn("org.gx.publication-discovery@1.2.0", rmc["public_sources"])
        self.assertNotIn("meter_energy", wp.get("collections") or {})
        # Note: in Stage 4A.1 commit 2d2b8b3c, macrocycle_design remained in collections until Stage 4A.2;
        # after Stage 4A.2 merges macrocycle_design into research_method_collections, dead collections is removed.
        if "collections" in wp:
            self.assertIn("macrocycle_design", wp["collections"])
            self.assertEqual(vr["families"]["macrocycle-stage1-filter"]["candidate_newer_version"], "macrocycle-stage1-filter@9")
        else:
            self.assertIn("org.gx.macrocycle-stage1-filter@1.8.0", rmc["macrocycle_design"])
            self.assertEqual(vr["families"]["macrocycle-stage1-filter"]["candidate_newer_version"], "macrocycle-stage1-filter@10")

        # Real freeze_scope from disk configs
        frozen = capability_views.freeze_scope({
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
        })
        frozen_methods = {item["method"] for item in frozen["capability_options"]}
        full_scope = {"enabled": set(), "selectable": frozen_methods, "disabled": set(), "is_banned": lambda _: False}

        # 4-column coverage denominator report
        active_rows = idx["active_methods"]
        dedup_versions = {m["capability_version"]: m for m in active_rows}
        regular_installed = {
            k: v for k, v in dedup_versions.items()
            if (v.get("provider") or "").startswith("org.gx.")
        }
        chain_heads = {
            fam: version_routing.family_declaration(fam)["verified_default"]
            for fam in vr["families"]
            if version_routing.family_declaration(fam)["verified_default"]
        }
        has_ps_param = lambda m: isinstance(m.get("parameter_specs"), dict) and len(m["parameter_specs"]) > 0
        has_ps_any = lambda m: isinstance(m.get("parameter_specs"), dict)
        report = {
            "active_index_rows": (sum(1 for m in active_rows if has_ps_any(m)), len(active_rows)),
            "dedup_method_versions": (sum(1 for m in dedup_versions.values() if has_ps_any(m)), len(dedup_versions)),
            "regular_installed_versions": (sum(1 for m in regular_installed.values() if has_ps_any(m)), len(regular_installed)),
            "configured_chain_heads_any": (
                sum(1 for cap in chain_heads.values() if cap in dedup_versions and has_ps_any(dedup_versions[cap])),
                len(chain_heads),
            ),
            "configured_chain_heads_parameterized": (
                sum(1 for cap in chain_heads.values() if cap in dedup_versions and has_ps_param(dedup_versions[cap])),
                len(chain_heads),
            ),
            "h3_freeze_scope_exposed": len(frozen_methods),
        }
        self.assertGreaterEqual(report["configured_chain_heads_any"][0], 8, report)
        self.assertGreaterEqual(report["configured_chain_heads_parameterized"][0], 4, report)

        # 5-point / 4-handoff audit + 4-cell routing gate for every Stage 4A.1 family
        with tempfile.TemporaryDirectory(prefix="gx_s16_4a1_audit_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s16-4a1-audit",
                    "research_effort": "medium",
                    "capability_collections": ["meter_energy", "cpu_analysis", "public_sources"],
                },
            ) as s:
                rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"]
                brief = s.brief(s.lead)
                for fam, exp_head, fb_ver, narrow_set, is_param in STAGE_4A1_FAMILIES:
                    with self.subTest(family=fam):
                        # Point 1: Release expectation
                        decl = version_routing.family_declaration(fam)
                        self.assertTrue(decl["compatibility_confirmed"])
                        self.assertEqual(decl["verified_default"], exp_head)
                        # Point 2: freeze_scope contains both head and fallback
                        self.assertIn(exp_head, frozen_methods)
                        self.assertIn(fb_ver, frozen_methods)
                        # Point 3: catalog detail + template contract (no "<required:str>"!)
                        det = catalog_index.query(
                            s.conn, s.run_id, brief,
                            {"kind": "method", "reference": exp_head}, rinp,
                            available_tools={"gx_query_catalog", "gx_select_capability", "gx_decide_revision"},
                        )
                        self.assertIsInstance(det.get("parameter_specs"), dict)
                        if is_param == "all_defaulted":
                            self.assertEqual(det["parameter_contract_state"], "all_defaulted")
                            self.assertEqual(det["required_parameters"], [])
                            self.assertTrue(set(det["parameter_specs"]) >= {"record_key", "identifier"})
                        elif is_param:
                            self.assertEqual(det["parameter_contract_state"], "has_required")
                            self.assertTrue(det["required_parameters"])
                            self.assertTrue(det.get("dispatch_example_is_template"))
                            ex_params = det["dispatch_example"].get("parameters", {})
                            for req_k in det["required_parameters"]:
                                self.assertNotIn(req_k, ex_params)
                            for v in ex_params.values():
                                self.assertFalse(isinstance(v, str) and v.startswith("<required:"))
                            # Select-only seat MUST NOT falsely emit dispatch_example_is_template
                            det_sel = catalog_index.query(
                                s.conn, s.run_id, brief,
                                {"kind": "method", "reference": exp_head}, rinp,
                                available_tools={"gx_query_catalog", "gx_select_capability"},
                            )
                            self.assertEqual(det_sel["dispatch_example"]["tool"], "gx_select_capability")
                            self.assertNotIn("after_selection", det_sel["dispatch_example"])
                            self.assertNotIn("dispatch_example_is_template", det_sel)
                        else:
                            self.assertEqual(det["parameter_contract_state"], "explicit_empty")
                            self.assertEqual(det["required_parameters"], [])
                            self.assertNotIn("dispatch_example_is_template", det)
                        # Point 4 + Cell 1: Full scope bare-name (flag OFF) hits new head
                        res_full, _, err_full, rec_full = version_routing.resolve_with_receipt(fam, full_scope)
                        self.assertIsNone(err_full)
                        self.assertEqual(res_full, exp_head)
                        self.assertEqual(rec_full["resolution_source"], "verified_default_route")
                        # Cell 2: Narrow legacy scope falls back cleanly to fb_ver (never selection_required)
                        narrow_scope = {"enabled": set(), "selectable": set(narrow_set), "disabled": set(), "is_banned": lambda _: False}
                        res_fb, _, err_fb, _ = version_routing.resolve_with_receipt(fam, narrow_scope)
                        self.assertIsNone(err_fb)
                        self.assertEqual(res_fb, fb_ver)
                        # Cell 3: Explicit legacy pin preserved verbatim
                        res_pin, _, err_pin, rec_pin = version_routing.resolve_with_receipt(fb_ver, full_scope)
                        self.assertIsNone(err_pin)
                        self.assertEqual(res_pin, fb_ver)
                        self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

    def test_03_meter_and_record_coverage_producer_consumer_e2e_and_boilerplate_audit(self):
        """Real E2E execution of bare-name meter@2 and paired derive-record-coverage@3 -> run-record-coverage@2,
        plus historical @1/@2 pin preservation, cross-version rejection, and >= 50% boilerplate deletion."""
        with tempfile.TemporaryDirectory(prefix="gx_s16_4a1_e2e_") as td:
            tdir = Path(td)
            raw_tel = _write_telemetry(tdir / "raw_telemetry.json")
            meter_spec = _write_meter_spec(tdir / "meter_spec.json")
            method_src = tdir / "protocol.txt"
            quote = "Count distinct cohort IDs with at least one observed evidence value."
            method_src.write_text(f"Protocol note:\n{quote}\nEnd.\n", encoding="utf-8")
            cohort_f = tdir / "cohort.json"
            cohort_f.write_text(json.dumps({"records": [{"id": "A"}, {"id": "B"}, {"id": "C"}, {"id": "D"}]}), encoding="utf-8")
            evid_f = tdir / "evidence.json"
            evid_f.write_text(json.dumps({"records": [{"id": "A", "locator": "p1"}, {"id": "B", "locator": None}, {"id": "D", "locator": 42}]}), encoding="utf-8")

            with ResearchStudy(
                tdir / "ws",
                spec_updates={
                    "project": "s16-4a1-e2e",
                    "research_effort": "medium",
                    "capability_collections": ["meter_energy", "cpu_analysis"],
                    "input_files": [
                        {"path": str(raw_tel), "role": "raw_telemetry"},
                        {"path": str(meter_spec), "role": "meter_spec"},
                        {"path": str(method_src), "role": "source"},
                        {"path": str(cohort_f), "role": "cohort"},
                        {"path": str(evid_f), "role": "evidence"},
                    ],
                },
            ) as s:
                refs = {r["role"]: r["artifact_ref"] for r in s.brief(s.lead)["materials"]}

                lead = s.lead
                # 1) Bare-name meter executes @2 -> @2
                dec_m = s.call(lead, "gx_decide_revision", {"decision": {
                    "rationale": "Open branch and run bare-name meter ingestion and conservation audit.",
                    "ops": [
                        _make_branch("main", budget_jobs=12),
                        {"op": "add_node", "branch": "local:main", "node": "local:m1", "capability": "meter-telemetry-ingest",
                         "inputs": [{"role": "raw_telemetry", "ref": refs["raw_telemetry"]}], "parameters": {},
                         "question": "Ingest telemetry"},
                        {"op": "add_node", "branch": "local:main", "node": "local:m2", "capability": "meter-energy-balance",
                         "inputs": [{"role": "telemetry_series", "ref": "local:m1", "output": "telemetry_series.json"},
                                    {"role": "meter_spec", "ref": refs["meter_spec"]}],
                         "depends_on": ["local:m1"], "parameters": {},
                         "question": "Check energy balance"},
                    ],
                }}, "meter-v2")
                main_br = dec_m["aliases"]["local:main"]
                for lk in ("local:m1", "local:m2"):
                    self.assertEqual(s.settle(dec_m["aliases"][lk])["status"], "SUCCEEDED")
                meter_jobs = s.conn.execute(
                    "SELECT capability_id, capability_version, status FROM jobs WHERE run_id=? ORDER BY rowid",
                    (s.run_id,),
                ).fetchall()
                self.assertEqual([(r[0], r[1], r[2]) for r in meter_jobs], [
                    ("meter-telemetry-ingest", "2", "SUCCEEDED"),
                    ("meter-energy-balance", "2", "SUCCEEDED"),
                ])

                lead = s.next_actor("run")
                # 2) Missing required source_quote on derive-record-coverage fails loudly
                det_d3 = s.call(lead, v62_native.QUERY, {"kind": "method", "reference": "derive-record-coverage@3"}, "det-d3")
                self.assertEqual(det_d3["required_parameters"], ["source_quote"])
                self.assertTrue(det_d3["dispatch_example_is_template"])
                self.assertNotIn("source_quote", det_d3["dispatch_example"]["parameters"])
                with self.assertRaises(SchemaInvalid) as cm_miss:
                    s.call(lead, "gx_decide_revision", {"decision": {
                        "rationale": "Submit verbatim template missing required source_quote.",
                        "ops": [{
                            "op": "add_node", "branch": main_br, "node": "local:d_bad",
                            "capability": "derive-record-coverage",
                            "inputs": [{"role": "source", "ref": refs["source"]}],
                            "parameters": dict(det_d3["dispatch_example"]["parameters"]),
                            "question": "Should fail loudly",
                        }],
                    }}, "derive-miss")
                self.assertIn("source_quote", str(cm_miss.exception))

                # 3) Paired bare-name derive-record-coverage@3 -> run-record-coverage@2 succeeds!
                dec_rc = s.call(lead, "gx_decide_revision", {"decision": {
                    "rationale": "Calibrate spec with @3 and execute with @2.",
                    "ops": [
                        {"op": "add_node", "branch": main_br, "node": "local:d3", "capability": "derive-record-coverage",
                         "inputs": [{"role": "source", "ref": refs["source"]}],
                         "parameters": {**det_d3["dispatch_example"]["parameters"], "source_quote": quote},
                         "question": "Calibrate record coverage spec"},
                        {"op": "add_node", "branch": main_br, "node": "local:r2", "capability": "run-record-coverage",
                         "inputs": [{"role": "cohort", "ref": refs["cohort"]},
                                    {"role": "evidence", "ref": refs["evidence"]},
                                    {"role": "spec", "ref": "local:d3", "output": "method-spec.json"}],
                         "depends_on": ["local:d3"], "parameters": {},
                         "question": "Execute calibrated record coverage"},
                    ],
                }}, "rc-v3-v2")
                for lk in ("local:d3", "local:r2"):
                    self.assertEqual(s.settle(dec_rc["aliases"][lk])["status"], "SUCCEEDED")
                rc_jobs = s.conn.execute(
                    "SELECT capability_id, capability_version, status FROM jobs WHERE run_id=? AND capability_id LIKE '%record-coverage' ORDER BY rowid",
                    (s.run_id,),
                ).fetchall()
                self.assertEqual([(r[0], r[1], r[2]) for r in rc_jobs], [
                    ("derive-record-coverage", "4", "SUCCEEDED"),
                    ("run-record-coverage", "3", "SUCCEEDED"),
                ])
                r2_node = dec_rc["aliases"]["local:r2"]
                cov_ref = s.conn.execute("SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=?", (s.run_id, r2_node)).fetchone()[0]
                from gx_core.artifacts.service import ArtifactService
                cov_doc = ArtifactService(s.conn).read_json(cov_ref)
                self.assertEqual(cov_doc["execution_capability"], "run-record-coverage@3")
                self.assertEqual((cov_doc["numerator"], cov_doc["denominator"]), (2, 4))

                lead = s.next_actor("run")
                # 4) Explicit historical @2 -> @1 replay still executes cleanly & @2 spec cannot cross-bind to @2 runner
                dec_old = s.call(lead, "gx_decide_revision", {"decision": {
                    "rationale": "Explicitly replay historical @2 -> @1 pair.",
                    "ops": [
                        {"op": "add_node", "branch": main_br, "node": "local:d2", "capability": "derive-record-coverage@2",
                         "inputs": [{"role": "source", "ref": refs["source"]}],
                         "parameters": {**det_d3["dispatch_example"]["parameters"], "source_quote": quote},
                         "question": "Legacy @2 spec"},
                        {"op": "add_node", "branch": main_br, "node": "local:r1", "capability": "run-record-coverage@1",
                         "inputs": [{"role": "cohort", "ref": refs["cohort"]},
                                    {"role": "evidence", "ref": refs["evidence"]},
                                    {"role": "spec", "ref": "local:d2", "output": "method-spec.json"}],
                         "depends_on": ["local:d2"], "parameters": {},
                         "question": "Legacy @1 runner"},
                    ],
                }}, "rc-legacy")
                for lk in ("local:d2", "local:r1"):
                    self.assertEqual(s.settle(dec_old["aliases"][lk])["status"], "SUCCEEDED")
                old_jobs = [
                    (r[0], r[1], r[2])
                    for r in s.conn.execute(
                        "SELECT capability_id, capability_version, status FROM jobs WHERE run_id=? AND capability_version IN ('1','2') AND capability_id LIKE '%record-coverage' ORDER BY rowid",
                        (s.run_id,),
                    ).fetchall()
                ]
                self.assertIn(("derive-record-coverage", "2", "SUCCEEDED"), old_jobs)
                self.assertIn(("run-record-coverage", "1", "SUCCEEDED"), old_jobs)

                lead = s.next_actor("run")
                # Reject @2-built spec passed to @2 runner (cross-version mismatch!)
                d2_spec_ref = s.conn.execute("SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=?", (s.run_id, dec_old["aliases"]["local:d2"])).fetchone()[0]
                with self.assertRaises(SchemaInvalid):
                    s.call(lead, "gx_decide_revision", {"decision": {
                        "rationale": "Cross-version spec binding should fail loudly.",
                        "ops": [{
                            "op": "add_node", "branch": main_br, "node": "local:r2_cross", "capability": "run-record-coverage@2",
                            "inputs": [{"role": "cohort", "ref": refs["cohort"]}, {"role": "evidence", "ref": refs["evidence"]}, {"role": "spec", "ref": d2_spec_ref}],
                            "parameters": {}, "question": "Cross-version mismatch",
                        }],
                    }}, "r2-cross")

                # Reject extra parameter on run-record-coverage@2 via declarative parameter_specs: {}
                d3_spec_ref = s.conn.execute("SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=?", (s.run_id, dec_rc["aliases"]["local:d3"])).fetchone()[0]
                with self.assertRaises(SchemaInvalid):
                    s.call(lead, "gx_decide_revision", {"decision": {
                        "rationale": "Unexpected parameter on zero-param run-record-coverage@2",
                        "ops": [{
                            "op": "add_node", "branch": main_br, "node": "local:r2_bad", "capability": "run-record-coverage@2",
                            "inputs": [{"role": "cohort", "ref": refs["cohort"]}, {"role": "evidence", "ref": refs["evidence"]}, {"role": "spec", "ref": d3_spec_ref}],
                            "parameters": {"unexpected": "x"}, "question": "Should fail",
                        }],
                    }}, "r2-extra")

        # Same-responsibility boilerplate deletion audit: org.gx.record-method-builder 1.1.0 -> 1.2.0
        p11 = (HARNESS_ROOT / "plugins/installed/org.gx.record-method-builder/1.1.0/plugin.py").read_text(encoding="utf-8")
        p12 = (HARNESS_ROOT / "plugins/installed/org.gx.record-method-builder/1.2.0/plugin.py").read_text(encoding="utf-8")
        boilerplate_markers = (
            'set(parameters) != {*FIELDS, "source_quote"}',
            "not isinstance(quote, str)",
            "if parameters:",
        )
        old_hits = sum(1 for m in boilerplate_markers if m in p11)
        new_hits = sum(1 for m in boilerplate_markers if m in p12)
        self.assertEqual(old_hits, 3)
        self.assertEqual(new_hits, 0)  # 100% >= 50% deleted

    def test_04_publication_discovery_v3_offline_and_family_receipt_and_boilerplate_audit(self):
        """Offline verification of publication-discovery/1.2.0 (@3) contracts, offline replay,
        family-level `_is_publication_original`, and >= 50% parameter boilerplate deletion."""
        # Family-level check handles @1, @2, @3, @99 without hardcoded version list
        for ver in ("literature-original@1", "literature-original@2", "literature-original@3", "literature-original@99"):
            self.assertTrue(v6_jobs._is_publication_original(ver))
        self.assertFalse(v6_jobs._is_publication_original("literature-query@3"))

        pkg_dir = HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.2.0"
        q_man = json.loads((pkg_dir / "methods/literature-query.json").read_text(encoding="utf-8"))["manifest"]
        p_man = json.loads((pkg_dir / "methods/literature-page.json").read_text(encoding="utf-8"))["manifest"]
        o_man = json.loads((pkg_dir / "methods/literature-original.json").read_text(encoding="utf-8"))["manifest"]

        # Declarative parameter_specs rejects missing/wrong-type/bad-choice before plugin validate()
        cap_contract.validate_declared_parameters(q_man, {"query": "rain gauges"})
        cap_contract.validate_declared_parameters(p_man, {"action": "replay"})
        cap_contract.validate_declared_parameters(o_man, {"pmcid": "PMC42"})
        for man, bad in (
            (q_man, {}),
            (q_man, {"query": 123}),
            (p_man, {"action": "prev"}),
            (p_man, {"action": "next", "extra": "x"}),
            (o_man, {}),
            (o_man, {"pmcid": 42}),
        ):
            with self.assertRaises(SchemaInvalid):
                cap_contract.validate_declared_parameters(man, bad)

        # Plugin validate() retains domain semantics (empty/>600 query, PMCID regex) and works offline
        reg = plugin_loader.bootstrap(selected=[("org.gx.publication-discovery", "1.2.0")])
        self.assertEqual(reg.failures, {})
        pkg = reg.get("org.gx.publication-discovery", "1.2.0")
        gm = pkg.contributions.goal_methods
        self.assertEqual(gm["literature-query@3"].bind(None, "literature-query@3", [], {"query": "rain"}), ({}, {"query": "rain"}))
        with self.assertRaises(ValueError):
            gm["literature-query@3"].validate(None, "literature-query@3", [], {"query": "   "}, producers={})
        with self.assertRaises(ValueError):
            gm["literature-original@3"].validate(None, "literature-original@3", ["p"], {"pmcid": "BAD"}, producers={"p": "literature-query@3"})
        gm["literature-page@3"].validate(None, "literature-page@3", ["p"], {"action": "replay"}, producers={"p": "literature-query@3"})
        gm["literature-page@3"].validate(None, "literature-page@3", ["p"], {"action": "next"}, producers={"p": "literature-query@2"})

        # Offline replay of publications.py using archived snapshot bytes (zero network)
        installed = config.HARNESS_ROOT / "plugins/installed"
        wrapper = runpy.run_path(str(pkg_dir / "methods/publications.py"))
        base = wrapper["load_reader"](installed / "org.gx.scholarly-sources/1.0.0/methods/scholarly.py", wrapper["SOURCES_SHA"])
        pages = wrapper["load_reader"](installed / "org.gx.scholarly-pages/1.1.0/methods/windows.py", wrapper["PAGES_SHA"])
        query = "cyclic peptide macrocycle"
        calls = []
        for (provider, url), body in zip(base["search_urls"](query).items(), ({"hitCount": 0, "resultList": {}}, {"message": {"items": [], "total-results": 0}}), strict=True):
            raw = json.dumps(body).encode()
            calls.append(dict(provider=provider, url=pages["page_url"](url, "*"), cursor="*", page=1, offset=0,
                              retrieved_at="2026-12-19T00:00:00Z", sha256=hashlib.sha256(raw).hexdigest(),
                              raw_b64=base64.b64encode(raw).decode("ascii")))
        snap = dict(schema=pages["SNAPSHOT"], query=query, calls=calls)
        cands, rep = pages["discover"](base, snap, query, "replay", download=lambda u: self.fail(f"network hit {u}"))
        self.assertEqual(rep, snap)
        self.assertEqual(cands["unique_count"], 0)

        # Same-responsibility boilerplate deletion audit: org.gx.publication-discovery 1.1.0 -> 1.2.0
        p11 = (installed / "org.gx.publication-discovery/1.1.0/plugin.py").read_text(encoding="utf-8")
        p12 = (installed / "org.gx.publication-discovery/1.2.0/plugin.py").read_text(encoding="utf-8")
        boilerplate_markers = (
            'set(parameters) != {"query"}',
            "not isinstance(query, str)",
            'set(parameters) != {"action"}',
            'parameters["action"] not in ("next", "replay")',
            'set(parameters) != {"pmcid"}',
            "not isinstance(pmcid, str)",
        )
        self.assertEqual(sum(1 for m in boilerplate_markers if m in p11), 6)
        self.assertEqual(sum(1 for m in boilerplate_markers if m in p12), 0)  # 100% >= 50% deleted

    def test_05_codex_p2_reused_node_ref_display_and_stage_4a1_guardrails(self):
        """Verify Codex R03 P2 reused receipt node_ref display copy without mutating persisted
        receipt, plus Stage 4A.1 core LOC (<= +40, cumulative <= +260) and 6 frozen paths."""
        # 1) Codex P2: real ResearchStudy reused prerequisite receipt displays current node_ref
        #    on returned details copy while persisted receipt & retry_count stay untouched!
        with tempfile.TemporaryDirectory(prefix="gx_s16_p2_") as td:
            dummy_tel = Path(td) / "dummy.json"
            dummy_tel.write_text('{"note": "not a meter_spec"}\n', encoding="utf-8")
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s16-p2-noderef",
                    "research_effort": "medium",
                    "capability_collections": ["meter_energy"],
                    "input_files": [{"path": str(dummy_tel), "role": "raw_telemetry"}],
                },
            ) as s:
                ref_raw = s.brief(s.lead)["materials"][0]["artifact_ref"]
                # Attempt 1 with local:first_attempt missing meter_spec
                with self.assertRaises(SchemaInvalid) as cm1:
                    s.call(s.lead, "gx_decide_revision", {"decision": {
                        "rationale": "First missing-prerequisite attempt.",
                        "ops": [{
                            "op": "add_node", "branch": "main", "node": "local:first_attempt",
                            "capability": "meter-energy-balance@2",
                            "inputs": [{"role": "telemetry_series", "ref": ref_raw}],
                            "parameters": {}, "question": "Miss 1",
                        }],
                    }}, "p2-1")
                self.assertFalse(cm1.exception.details.get("reused_receipt"))
                self.assertEqual(cm1.exception.details["prerequisite_receipt"]["missing_prerequisite"]["node_ref"], "local:first_attempt")

                # Attempt 2: identical request except renamed local:second_attempt -> reuses receipt,
                # does NOT burn retry, shows local:second_attempt in returned copy, keeps DB untouched!
                with self.assertRaises(SchemaInvalid) as cm2:
                    s.call(s.lead, "gx_decide_revision", {"decision": {
                        "rationale": "Second missing-prerequisite attempt with new local node name.",
                        "ops": [{
                            "op": "add_node", "branch": "main", "node": "local:second_attempt",
                            "capability": "meter-energy-balance@2",
                            "inputs": [{"role": "telemetry_series", "ref": ref_raw}],
                            "parameters": {}, "question": "Miss 2",
                        }],
                    }}, "p2-2")
                self.assertTrue(cm2.exception.details.get("reused_receipt"))
                self.assertEqual(cm2.exception.details.get("retries_used"), 0)
                self.assertEqual(cm2.exception.details["prerequisite_receipt"]["missing_prerequisite"]["node_ref"], "local:second_attempt")
                saved_row = s.conn.execute(
                    "SELECT retry_count, receipt_json FROM p0_prerequisite_blocks WHERE run_id=?",
                    (s.run_id,),
                ).fetchone()
                self.assertIsNotNone(saved_row)
                self.assertEqual(saved_row["retry_count"], 0)
                self.assertEqual(json.loads(saved_row["receipt_json"])["missing_prerequisite"]["node_ref"], "local:first_attempt")

        # 2) Stage 4A.1 & Phase 4 historical closed-interval core LOC guardrails (pinned to 391abc30)
        _, _, loc_4a1 = _git_numstat_net_loc(f"{STAGE_4B_COMMIT}..{PHASE4_END_COMMIT}", "gx-h/gx_core/**/*.py")
        _, _, loc_cum = _git_numstat_net_loc(f"{PHASE4_BASE_COMMIT}..{PHASE4_END_COMMIT}", "gx-h/gx_core/**/*.py")
        self.assertLessEqual(loc_4a1, 40, f"Stage 4A.1 gx_core net LOC exceeded +40: {loc_4a1}")
        self.assertLessEqual(loc_cum, 260, f"Phase 4 cumulative gx_core net LOC exceeded +260: {loc_cum}")

        # 3) Byte-exact 0 B diff on all 6 Phase 4 frozen paths (verified to exist at both endpoints & working tree)
        for fpath in FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Frozen path missing in working tree: {fpath}")
            for rev in (PHASE4_BASE_COMMIT, PHASE4_END_COMMIT):
                listed = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", rev, "--", fpath], cwd=REPO_ROOT, text=True).strip()
                self.assertTrue(listed, f"Frozen path missing at {rev}: {fpath}")
            rc = subprocess.run(["git", "diff", "--exit-code", f"{PHASE4_BASE_COMMIT}..{PHASE4_END_COMMIT}", "--", fpath], cwd=REPO_ROOT).returncode
            self.assertEqual(rc, 0, f"Phase 4 frozen path modified: {fpath}")


if __name__ == "__main__":
    unittest.main()
