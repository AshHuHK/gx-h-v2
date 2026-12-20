"""Step 17 Phase 5 Stage 5.1 Verification:
1. D2: Formal Job outputs stamp declared `output_slots.<name>.object_type` from verified frozen manifest only
   (never propagates dir types to members/logs/receipts, strictly omits when undeclared).
2. D3: `run_input` (opening, reopen, conflict rejection, successor), `v621_assignment` (`assign-material` + companion),
   single batch reader `object_types_for_refs`, and `brief['materials']` / `catalog_survey.available_inputs` / module handoff.
3. 1B Discovery Trust Boundary: `derived_transform` self-declared `output_object_type` and `metadata.object_type` backflow
   are stripped from discovery inputs; same ref with vs without self-tag yields byte-identical discovery + frozen `capability_summary`.
4. Detail view `material_fit` surfaces `object_type_incompatible` when role names match with conflicting object types.
5. `v623_exposure` single-sources `evidence_delivery.JSON_READ_VIEW_SCHEMAS` with zero hardcoded literals; Phase 5 frozen paths `0 B`.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts.service import ArtifactService, attach_authorized_object_types, object_types_for_refs
from gx_core.capabilities import contract as capability_contract, manifest as cap_manifest, shipped
from gx_core.errors import IdempotencyConflict, SchemaInvalid, VersionImmutable
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    catalog_survey,
    evidence_delivery,
    python_transform,
    successor,
    v621_assignment,
    v623_exposure,
    v6_goal,
)

PHASE5_BASE_COMMIT = "391abc303bba8e6e055463fe0fe87fce3aa29788"
PHASE5_FINAL_COMMIT = "11888d67f83f0f3898d583f03927420c80357cd0"
PHASE5_FROZEN_PATHS = (
    "gx-h/contracts",
    "gx-h/contracts/db_schema.sql",
    "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
    "gx-h/gx_core/p0/v62_lead.py",
    "gx-h/gx_core/p0/capability_summary.py",
)


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


class Step17Phase5Stage51Tests(unittest.TestCase):
    def test_01_d3_run_input_object_type_conflict_reopen_successor_and_untyped_parity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = _write_json(root / "raw.json", {"site_id": "P", "intervals": []})
            f2 = _write_json(root / "spec.json", {"site_id": "P", "tolerance_kwh": 0.05})
            acq = _write_json(root / "acq.json", {
                "data": "dataset.v1/site-p-day2",
                "sample": "site-p-day2",
                "acquisition": "run-site-p-day2",
                "source": "archive/site-p-day2",
                "sampling": "series-site-p-day2",
                "publication": [],
                "processing": [],
                "applicability": "installed site-p meter telemetry",
            })

            # 1) Invalid object_type fails loudly at cli_spec with field
            cfg_bad = _write_json(root / "cfg_bad.json", {
                "project": "p5-test", "research_effort": "quick",
                "input_files": [{"path": str(f1), "role": "raw_telemetry", "object_type": "BadType"}],
            })
            ns_bad = SimpleNamespace(goal_config=cfg_bad, goal="Test", historical_replay=False,
                                     input=None, research_effort=None, capability=None, command="research")
            with self.assertRaises(SchemaInvalid) as cm_bad:
                v6_goal.cli_spec(ns_bad)
            self.assertEqual(cm_bad.exception.details.get("reason"), "invalid_object_type")

            # 2) Valid object_type accepted on cli_spec & successor.freeze_files
            cfg_ok = _write_json(root / "cfg_ok.json", {
                "project": "p5-test", "research_effort": "quick",
                "input_files": [
                    {"path": str(f1), "role": "raw_telemetry", "object_type": "meter.raw_telemetry/1"},
                    {"path": str(f2), "role": "meter_spec"},
                ],
            })
            ns_ok = SimpleNamespace(goal_config=cfg_ok, goal="Test", historical_replay=False,
                                    input=None, research_effort=None, capability=None, command="research")
            spec_ok = v6_goal.cli_spec(ns_ok)
            self.assertEqual(spec_ok["input_files"][0]["object_type"], "meter.raw_telemetry/1")
            self.assertNotIn("object_type", spec_ok["input_files"][1])

            frozen = successor.freeze_files(root / "succ", {
                "input_files": [{"path": str(f1), "role": "raw_telemetry", "object_type": "meter.raw_telemetry/1"}]
            })
            self.assertEqual(frozen["input_files"][0]["object_type"], "meter.raw_telemetry/1")

            # 3) Conflicting object_type on identical (path, media_type) MUST raise SchemaInvalid (never first-wins)
            with self.assertRaises(AssertionError) as cm_conf:
                with ResearchStudy(
                    root / "conflict_run",
                    spec_updates={
                        "research_effort": "quick",
                        "capabilities": [shipped.ARTIFACT_ANALYSIS],
                        "input_files": [
                            {"role": "a", "path": str(f1), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                            {"role": "b", "path": str(f1), "media_type": "application/json", "object_type": "meter.spec/1"},
                        ],
                    },
                ):
                    pass
            self.assertIn("Conflicting object_type", str(cm_conf.exception))

            # 4) Live study: typed + untyped run_input -> describe, brief['materials'], available_inputs, reopen guard
            with ResearchStudy(
                root / "live_d3",
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": [shipped.ARTIFACT_ANALYSIS],
                    "input_files": [
                        {"role": "raw_telemetry", "path": str(f1), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                        {"role": "meter_spec", "path": str(f2), "media_type": "application/json"},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                mats = {m["role"]: m for m in brief["materials"] if m.get("role") in ("raw_telemetry", "meter_spec")}
                self.assertEqual(mats["raw_telemetry"].get("object_type"), "meter.raw_telemetry/1")
                self.assertNotIn("object_type", mats["meter_spec"])

                assets = ArtifactService(s.conn)
                d_raw = assets.describe(mats["raw_telemetry"]["artifact_ref"])
                d_spec = assets.describe(mats["meter_spec"]["artifact_ref"])
                self.assertEqual(d_raw.get("object_type"), "meter.raw_telemetry/1")
                self.assertNotIn("object_type", d_spec)
                self.assertEqual(
                    object_types_for_refs(s.conn, s.run_id, [d_raw["artifact_ref"], d_spec["artifact_ref"]]),
                    {d_raw["artifact_ref"]: "meter.raw_telemetry/1"},
                )

                # Reopen same run_key with changed object_type MUST fail VersionImmutable
                run_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                prior_spec = json.loads(run_row["inputs_json"])["inputs"]["p0_spec"]
                mutated = json.loads(json.dumps(prior_spec))
                mutated["input_files"][0]["object_type"] = "meter.spec/1"
                with self.assertRaises(VersionImmutable):
                    v6_goal.start(s.conn, mutated, run_key="reopen-ot-mismatch", current=run_row)

                # Accept 1 decision so v621_assignment.assign can legally deliver a typed material mid-run!
                dec = s.call(s.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Open observation phase.",
                    "evidence_refs": [d_raw["artifact_ref"]],
                    "ops": [{"op": "open_branch", "branch": "local:b1", "hypothesis": "Initial check", "budget_limits": {"job_submissions": 2}}],
                }}, "dec-1")
                f3 = _write_json(root / "raw_day2.json", {"site_id": "P", "day": 2})
                f3_sha = hashlib.sha256(f3.read_bytes()).hexdigest()
                rec1 = v621_assignment.assign(
                    s.conn, s.run_id, after_decision=dec["decision_ref"],
                    source="site-p-day2", path=str(f3), sha256=f3_sha,
                    role="raw_telemetry", metadata_path=str(acq),
                    actor="operator", media_type="application/json",
                    object_type="meter.raw_telemetry/1",
                )
                self.assertEqual(rec1.get("object_type"), "meter.raw_telemetry/1")
                self.assertEqual(assets.describe(rec1["artifact_ref"]).get("object_type"), "meter.raw_telemetry/1")
                # Replay with same source + same after_decision is idempotent (1 assigned event)
                rec1_replay = v621_assignment.assign(
                    s.conn, s.run_id, after_decision=dec["decision_ref"],
                    source="site-p-day2", path=str(f3), sha256=f3_sha,
                    role="raw_telemetry", metadata_path=str(acq),
                    actor="operator", media_type="application/json",
                    object_type="meter.raw_telemetry/1",
                )
                self.assertEqual(rec1_replay["artifact_ref"], rec1["artifact_ref"])
                self.assertEqual(
                    s.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='v621.material.assigned'", (s.run_id,)).fetchone()[0],
                    1,
                )
                # Untyped assignment omits object_type cleanly from provenance & material
                f4 = _write_json(root / "extra_untyped.json", {"note": "untyped"})
                f4_sha = hashlib.sha256(f4.read_bytes()).hexdigest()
                rec_untyped = v621_assignment.assign(
                    s.conn, s.run_id, after_decision=dec["decision_ref"],
                    source="site-p-extra", path=str(f4), sha256=f4_sha,
                    role="extra_note", metadata_path=str(acq),
                    actor="operator", media_type="application/json",
                )
                self.assertNotIn("object_type", rec_untyped)
                self.assertNotIn("object_type", assets.describe(rec_untyped["artifact_ref"]))
                # Verify acquisition metadata untouched (no object_type stuffed into acquisition)
                obs_ev = s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.observation.added' AND json_extract(payload_json,'$.artifact_ref')=?",
                    (s.run_id, rec1["artifact_ref"]),
                ).fetchone()
                self.assertIsNotNone(obs_ev)
                self.assertNotIn("object_type", json.loads(obs_ev[0]).get("acquisition") or {})

                # New decision + same source -> IdempotencyConflict
                s.advance()
                lead2 = s.next_actor("run")
                dec2 = s.call(lead2, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Second decision.",
                    "evidence_refs": [d_raw["artifact_ref"]],
                    "ops": [{"op": "open_branch", "branch": "local:b2", "hypothesis": "Followup", "budget_limits": {"job_submissions": 1}}],
                }}, "dec-2")
                with self.assertRaises(IdempotencyConflict):
                    v621_assignment.assign(
                        s.conn, s.run_id, after_decision=dec2["decision_ref"],
                        source="site-p-day2", path=str(f3), sha256=f3_sha,
                        role="raw_telemetry", metadata_path=str(acq),
                        actor="operator", media_type="application/json",
                        object_type="meter.raw_telemetry/1",
                    )

    def test_02_1b_discovery_trust_boundary_metadata_strip_and_detail_material_fit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = _write_json(root / "raw.json", {"value": 42})
            with ResearchStudy(
                root / "trust_study",
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": [shipped.ARTIFACT_ANALYSIS],
                    "input_files": [
                        {"role": "telemetry_series", "path": str(f1), "media_type": "application/json", "object_type": "meter.spec/1"},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                ref_in = next(m["artifact_ref"] for m in brief["materials"] if m.get("role") == "telemetry_series")

                # 1) Create a derived_transform with self-declared output_object_type
                res_x = s.call(s.lead, "gx_python_transform", {
                    "inputs": [ref_in],
                    "code": "import json; json.dump({'ok': True}, open(OUTPUT_PATH, 'w'))",
                    "output_filename": "adj_series.json",
                    "output_object_type": "meter.time_series/1",
                }, "xf-1")
                ref_x = res_x["artifact_ref"]
                self.assertEqual(object_types_for_refs(s.conn, s.run_id, [ref_x]), {ref_x: "meter.time_series/1"})
                self.assertEqual(object_types_for_refs(s.conn, s.run_id, [ref_x], exclude_derived=True), {})

                # 2) Same ref with vs without provenance.object_type AND metadata.object_type backflow probe -> byte-identical!
                probe_row = {"artifact_ref": ref_x, "role": "telemetry_series", "name": "adj_series.json",
                             "object_type": "meter.time_series/1", "metadata": {"object_type": "meter.time_series/1", "keep": 1}}
                cleaned_with_tag = attach_authorized_object_types(s.conn, s.run_id, [probe_row])
                self.assertNotIn("object_type", cleaned_with_tag[0])
                self.assertNotIn("object_type", cleaned_with_tag[0]["metadata"])
                self.assertEqual(cleaned_with_tag[0]["metadata"]["keep"], 1)

                # Toggle the SAME ref in DB to omit object_type and confirm byte-identical output & capability_summary fit
                orig_prov = s.conn.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (ref_x,)).fetchone()[0]
                stripped_prov = {k: v for k, v in json.loads(orig_prov).items() if k != "object_type"}
                method_row = {
                    "kind": "method", "capability_version": "meter-energy-balance@3",
                    "inputs": ["telemetry_series"],
                    "input_slot_specs": [{"role": "telemetry_series", "order": 0, "required": True, "optional": False, "object_type": "meter.time_series/1"}],
                    "input_object_types": {"telemetry_series": "meter.time_series/1"},
                }
                fit_with_tag = capability_summary.evaluate_material_fit(
                    method_row,
                    capability_summary.normalize_visible_materials({"materials": cleaned_with_tag}),
                )
                s.conn.execute("UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?", (json.dumps(stripped_prov), ref_x))
                cleaned_silent = attach_authorized_object_types(s.conn, s.run_id, [probe_row])
                fit_silent = capability_summary.evaluate_material_fit(
                    method_row,
                    capability_summary.normalize_visible_materials({"materials": cleaned_silent}),
                )
                self.assertEqual(cleaned_with_tag, cleaned_silent)
                self.assertEqual(fit_with_tag, fit_silent)
                self.assertEqual(fit_with_tag["state"], "needs_binding")
                self.assertEqual(fit_with_tag["slot_reasons"][0]["reason"], "unverified_material_object_type")

                # 3) Same-role wrong-type formal material: evaluate_material_fit reports object_type_incompatible
                mat_wrong = attach_authorized_object_types(s.conn, s.run_id, [{"artifact_ref": ref_in, "role": "telemetry_series", "name": "raw.json"}])
                self.assertEqual(mat_wrong[0]["object_type"], "meter.spec/1")
                fit_wrong = capability_summary.evaluate_material_fit(
                    method_row,
                    capability_summary.normalize_visible_materials({"materials": mat_wrong}),
                )
                self.assertEqual(fit_wrong["state"], "missing")
                self.assertEqual(fit_wrong["slot_reasons"][0]["reason"], "object_type_incompatible")

                # 4) Advance Lead brief so real v6_goal._brief exposes ref_x in evidence_refs;
                #    catalog_survey.describe surfaces visible derived_transform while stripping self-declared object_type
                s.call(s.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Open branch after derived transform.",
                    "evidence_refs": [ref_in],
                    "ops": [{"op": "open_branch", "branch": "local:b1", "hypothesis": "Check survey", "budget_limits": {"job_submissions": 1}}],
                }}, "dec-survey")
                s.advance()
                lead2 = s.next_actor("run")
                brief_after = s.brief(lead2)
                self.assertIn(ref_x, brief_after["evidence_refs"])
                survey = catalog_survey.describe(s.conn, brief_after, None, {})
                by_ref = {item["artifact_ref"]: item for item in survey["available_inputs"]}
                self.assertIn(ref_in, by_ref)
                self.assertEqual(by_ref[ref_in].get("object_type"), "meter.spec/1")
                self.assertIn(ref_x, by_ref)
                self.assertEqual(by_ref[ref_x].get("kind"), "derived_transform")
                self.assertNotIn("object_type", by_ref[ref_x])

                # 5) Detail view (catalog_index.query) attaches material_fit when role_names_match has object_type conflict
                from unittest.mock import patch
                fake_row = {
                    "kind": "method", "reference": "fake-typed@1", "status": "available",
                    "execution_granted": True, "provider": "test", "installation_status": "installed",
                    "capability_version": "fake-typed@1", "digest": "fake-digest-1",
                    "inputs": ["telemetry_series"],
                    "input_slot_specs": [{"role": "telemetry_series", "order": 0, "required": True, "optional": False, "object_type": "meter.time_series/1"}],
                    "input_object_types": {"telemetry_series": "meter.time_series/1"},
                    "outputs": [], "method_card": {},
                }
                orig_dedup = catalog_index._dedup_rows
                with patch.object(catalog_index, "_dedup_rows", side_effect=lambda rows: [*orig_dedup(rows), fake_row]):
                    det = catalog_index.query(
                        s.conn, s.run_id, brief_after,
                        {"kind": "method", "reference": "fake-typed@1"},
                        {"harness_policy": brief_after.get("harness_policy")},
                    )
                cov = det.get("input_coverage") or {}
                self.assertEqual(cov.get("status"), "role_names_match")
                self.assertIn("material_fit", cov)
                self.assertEqual(cov["material_fit"]["state"], "missing")
                self.assertEqual(cov["material_fit"]["slot_reasons"][0]["reason"], "object_type_incompatible")

    def test_03_v623_exposure_single_source_and_phase5_frozen_paths(self):
        # 1) v623_exposure has ZERO hardcoded JSON read-view schema literals
        src = (HARNESS_ROOT / "gx_core/p0/v623_exposure.py").read_text(encoding="utf-8")
        self.assertNotIn("gx.artifact.json_index/1", src)
        self.assertNotIn("gx.artifact.json_projection/1", src)
        self.assertIn("JSON_READ_VIEW_SCHEMAS", src)
        self.assertTrue(v623_exposure._is_json_read_view({"schema": evidence_delivery.JSON_INDEX_SCHEMA}))
        self.assertTrue(v623_exposure._is_json_read_view({"schema": evidence_delivery.JSON_PROJECTION_SCHEMA}))
        self.assertFalse(v623_exposure._is_json_read_view({"schema": "gx.artifact.text/1"}))
        self.assertFalse(v623_exposure._is_json_read_view({"schema": ""}))

        # 2) All 5 Phase 5 frozen paths existed at 391abc30 and had 0 B diff across closed Phase 5 (391abc30..11888d67)
        for fpath in PHASE5_FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Phase 5 frozen path missing: {fpath}")
            listed = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", PHASE5_BASE_COMMIT, "--", fpath], text=True
            ).strip()
            self.assertTrue(listed, f"Phase 5 frozen path missing at {PHASE5_BASE_COMMIT}: {fpath}")
            rc = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "diff", "--exit-code", PHASE5_BASE_COMMIT, PHASE5_FINAL_COMMIT, "--", fpath]
            ).returncode
            self.assertEqual(rc, 0, f"Phase 5 frozen path modified in closed Phase 5: {fpath}")

        # 3) Zero .pyc inside gx-h/plugins/
        self.assertEqual(list((HARNESS_ROOT / "plugins").rglob("*.pyc")), [])

    def test_04_d2_formal_job_output_object_type_stamping_and_dir_isolation(self):
        """Real JobService execution stamps output_slots.<name>.object_type ONLY on exact declared outputs (never dir members or logs)."""
        from unittest.mock import patch
        from gx_core import budgets, config
        from gx_core.capabilities import environments, ladder, manifest as cap_manifest_mod, registry, storage
        from gx_core.context import Ctx, Principal
        from gx_core.governance import assets as gov_assets, checks, reviews
        from gx_core.jobs.service import JobService, PURPOSE_WORKFLOW
        from gx_core.persistence import records, store
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deployment = root / "deploy"
            script_dir = deployment / "adapters/local/d2_test"
            script_dir.mkdir(parents=True, exist_ok=True)
            (deployment / "gx_core").symlink_to(HARNESS_ROOT / "gx_core", target_is_directory=True)
            (script_dir / "emit.py").write_text(
                "import argparse, json, pathlib, sys\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--mode', default='ok')\n"
                "p.add_argument('--out', default='')\n"
                "args = p.parse_args()\n"
                "if args.mode == 'sleep':\n"
                "    import time; time.sleep(30)\n"
                "out = pathlib.Path(args.out); out.mkdir(parents=True, exist_ok=True)\n"
                "(out / 'series.json').write_text(json.dumps({'ok': 1}), encoding='utf-8')\n"
                "d = out / 'extra_dir'; d.mkdir(exist_ok=True); (d / 'member.json').write_text('{}', encoding='utf-8')\n",
                encoding="utf-8",
            )
            (script_dir / "parser.py").write_text(
                "ENTRYPOINT_PROBE = {'argv': ['{env.python}', '-I', '-B', '{entry_script}', '--help'], 'ok_exit_codes': [0], 'expect': '--mode', 'timeout_seconds': 30}\n"
                "def smoke_request(): return {'inputs': {}, 'parameters': {'mode': 'ok'}}\n"
                "def slow_request(): return {'inputs': {}, 'parameters': {'mode': 'sleep'}, 'wall_seconds': 1}\n"
                "def malformed_request(): return {'inputs': {}, 'parameters': {'mode': 'bad'}}\n"
                "def validate_inputs(inputs, parameters):\n"
                "    return [] if parameters.get('mode', 'ok') in ('ok', 'sleep') else ['bad mode']\n"
                "def parse(job):\n"
                "    return {\n"
                "        'report': {'schema': 'gx.d2_report/1', 'ok': True},\n"
                "        'notes': {'schema': 'gx.d2_notes/1', 'ok': True},\n"
                "    }\n"
                "def classify_failure(job): return None\n",
                encoding="utf-8",
            )
            db = root / "gx.db"
            conn = store.open_store(db)
            try:
                with patch.object(config, "HARNESS_ROOT", deployment), \
                     patch.object(cap_manifest_mod, "HARNESS_ROOT", deployment):
                    actor = "d2-test"
                    ctx = Ctx(conn=conn, principal=Principal(subject=actor, scope="operator"), tool="tests")
                    environments.register(
                        conn,
                        {"env_id": "d2-py", "kind": "SYSTEM_BINARY", "python_executable": sys.executable},
                        actor=actor,
                    )
                    entry_ref = registry.publish_script(ctx, "adapters/local/d2_test/emit.py")
                    parser_ref = registry.publish_script(ctx, "adapters/local/d2_test/parser.py")
                    bundle = {
                        "entry_script": entry_ref,
                        "parser": parser_ref,
                        "manifest": {
                            "capability_id": "d2-typed-emitter",
                            "version": "1",
                            "kind": "UTILITY",
                            "env_id": "d2-py",
                            "entry": {"argv_template": ["{env.python}", "-I", "-B", "{entry_script}", "--mode", "{param.mode}", "--out", "{out.dir}"]},
                            "weights": [],
                            "required_data": [],
                            "resources": {"cpu_threads": 1, "wall_seconds": 30},
                            "outputs": [
                                {"name": "series.json", "kind": "file:job_output", "required": True},
                                {"name": "report", "kind": "json_report", "required": True},
                                {"name": "notes", "kind": "json_report", "required": True},
                                {"name": "extra_dir", "kind": "dir:job_output_file", "required": True},
                            ],
                            "parameter_defaults": {"mode": "ok"},
                            "method_card": {"family": "d2_test", "objective": "test", "mechanism": "test", "estimator": "test", "training_data_lineage": "none"},
                            "applicable_domain": {
                                "gx.method_contract/1": {
                                    "output_slots": {
                                        "series.json": {"object_type": "meter.time_series/1"},
                                        "report": {"object_type": "meter.balance_report/1"},
                                        "extra_dir": {"object_type": "meter.bundle_dir/1"},
                                    },
                                    "parameter_specs": {"mode": {"type": "str"}},
                                }
                            },
                            "source": {"path": "{harness}/adapters/local/d2_test/emit.py", "sha256": entry_ref["sha256"]},
                            "licence": "UNVERIFIED",
                            "licence_basis": "test",
                            "limitations": "test",
                        },
                    }
                    cand = registry.register_candidate(ctx, bundle)
                    cap_ver = cand["capability_version"]
                    subject = ladder.subject_of(registry.candidate(conn, cap_ver))
                    reviewer = Ctx(conn=conn, tool="tests", principal=Principal(
                        subject="fixture-reviewer", scope="operator", source="interactive_terminal",
                    ))
                    for scan in checks.run_checks(ctx, subject, ["scope_scan"]):
                        for item in scan["diagnostics"]:
                            checks.adjudicate(reviewer, check_run_id=scan["check_run_id"],
                                              fingerprint=item["fingerprint"], decision="ACCEPTED", person=True,
                                              note="d2 test fixture")
                    reviews.record_human_review(reviewer, subject=subject, verdict="APPROVE", note="d2 test fixture")
                    ladder.advance(ctx, cap_ver)
                    gov_assets.promote(ctx, "d2-typed-emitter", "1", "REVIEWED", cand["manifest_sha256"])
                    deadline = time.monotonic() + 30
                    while True:
                        res = ladder.advance(ctx, cap_ver)
                        if "still running" not in (res["stopped"] or ""):
                            break
                        self.assertLess(time.monotonic(), deadline, res["stopped"])
                        time.sleep(0.1)
                    self.assertIsNone(res["stopped"])
                    for state in ("VALIDATED", "APPROVED", "ACTIVE"):
                        gov_assets.promote(ctx, "d2-typed-emitter", "1", state, cand["manifest_sha256"])
                    shipped.attach(ctx, cap_ver)

                    budget_ref = budgets.create_root(conn, run_id=None, actor=actor)
                    with store.transaction(conn) as tx:
                        run_id = records.create_run(tx, objective="d2 test", project_ref="p", actor=actor, budget_ref=budget_ref)
                        for state in ("AUDITING", "PLANNING", "ACTIVE"):
                            store.transition(tx, machine="run", subject_id=run_id, to_state=state, actor=actor)
                    artifacts = storage.artifact_service(conn)
                    inputs = artifacts.make_input_manifest(namespace="d2/input", rel_path="inputs.json", run_id=run_id, entries=[])
                    js = JobService(conn, actor=actor)
                    job = js.submit(
                        run_id=run_id, purpose=PURPOSE_WORKFLOW, input_manifest_ref=inputs.artifact_ref,
                        capability_version=cap_ver, parameters={"mode": "ok"}, idempotency_key="d2-job-1",
                    )
                    done = js.wait(job["job_id"], timeout_seconds=30)
                    self.assertEqual(done["status"], "SUCCEEDED", done.get("failure"))
                    by_name = {o["output_name"]: o["artifact_ref"] for o in done["outputs"]}
                    # 1) Declared file:job_output carries object_type & kind="job_output"
                    d_series = artifacts.describe(by_name["series.json"])
                    self.assertEqual(d_series["kind"], "job_output")
                    self.assertEqual(d_series.get("object_type"), "meter.time_series/1")
                    # 2) Declared documents_out carries object_type; undeclared documents_out omits object_type
                    self.assertEqual(artifacts.describe(by_name["report"]).get("object_type"), "meter.balance_report/1")
                    self.assertNotIn("object_type", artifacts.describe(by_name["notes"]))
                    # 3) Directory member file does NOT inherit directory object_type
                    member_refs = [ref for name, ref in by_name.items() if name.startswith("extra_dir/")]
                    self.assertTrue(member_refs, by_name)
                    for mref in member_refs:
                        self.assertNotIn("object_type", artifacts.describe(mref))
                    # 4) Logs strictly omit object_type
                    for log_name in ("stdout", "stderr"):
                        if log_name in by_name:
                            self.assertNotIn("object_type", artifacts.describe(by_name[log_name]))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
