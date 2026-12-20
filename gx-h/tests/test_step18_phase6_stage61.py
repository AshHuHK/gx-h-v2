"""Step 18 Phase 6 Stage 6.1 Verification:
1. Pinned 11888d67 AST import multiset gate across ALL gx-h/gx_core/**/*.py files + 3 controls.
2. draft_promoter.py <-> admission.py contract alignment & fixtures_template verification.
3. org.gx.record-method-builder/1.3.0 (derive-record-coverage@4 -> run-record-coverage@3):
   records.coverage_spec/1 typed slot, build-derived slot_positions.json, zero regex argv parser,
   defaulted-param omission (v6_jobs:434), role permutation, and same-bytes/diff-ref rejection.
4. org.gx.publication-discovery/1.3.0 (literature-{query,page,original}@4):
   literature.candidate_set/1 vs literature.search_snapshot/1 cross-edge separation and offline
   zero-network execution mocking strictly at download boundary.
5. Canonical single-source meter_object.py deterministic sync + reader_loader.py dedup +
   3 failing negative controls + offline historical pin replay of archived 1.2.0.
6. Exp C (M1 onboarding experiment): unseen plain numeric statistical method via
   single-script GX_METHOD_SPEC -> thin_compiler -> real admission.admit -> catalog discovery ->
   real Job execution -> rebuild determinism, plus ephemeral gx_python_transform contrast.
"""
from __future__ import annotations

import ast
import base64
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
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
from gx_core import config
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, project_drafts, v6_jobs
from gx_core.plugins import admission, catalog as plugin_catalog, loader as plugin_loader
from gx_plugin_build import draft_promoter, release_sync, thin_compiler

PHASE5_FINAL_COMMIT = "11888d67f83f0f3898d583f03927420c80357cd0"

# Statically pinned line-number-free AST import multiset from 11888d67 across all 362 gx_core/**/*.py files:
#   2 generic non-domain files (4 statements) + 6 historical gx_struct_math files (9 statements) = 13 statements.
PINNED_11888D67_AST_MULTISET: Counter[tuple[str, str]] = Counter({
    # 2 generic non-domain files (4 statements)
    ("gx_core/p0/scientific_units.py", "from:gx_libs.scientific_units:assess_reading,canonical_quantity,convert_fraction,convert_value,identity_key,intrinsic_kind,json_decimal,numeric_value,physical_quantity,same_value,unit_spec,worker_scalar"): 1,
    ("gx_core/plugins/cli.py", "from:gx_libs.gx_plugin_build.draft_promoter:add_command"): 1,
    ("gx_core/plugins/cli.py", "from:gx_libs.gx_plugin_build.draft_promoter:promote_draft_cli"): 1,
    ("gx_core/plugins/cli.py", "from:gx_libs.gx_plugin_build.thin_compiler:compile_package"): 1,
    # 6 historical gx_struct_math fallback files (9 statements)
    ("gx_core/p0/consumption_gate.py", "from:gx_struct_math:check_specified_closure,parse_structure_text"): 1,
    ("gx_core/p0/design_charter.py", "import:gx_struct_math"): 1,
    ("gx_core/p0/evidence_audit_closeout.py", "import:gx_struct_math"): 1,
    ("gx_core/p0/lineage_orthogonality.py", "from:gx_libs.gx_struct_math:infer_architecture_family"): 1,
    ("gx_core/p0/sci_verification.py", "from:gx_struct_math.parser:_extract_cif_loops,_parse_int"): 1,
    ("gx_core/p0/sci_verification.py", "from:gx_struct_math:conformer"): 1,
    ("gx_core/p0/sci_verification.py", "import:gx_struct_math"): 1,
    ("gx_core/p0/v62_outputs.py", "from:gx_struct_math.conformer:DIGEST_VERSION"): 1,
    ("gx_core/p0/v62_outputs.py", "from:gx_struct_math.conformer:conformer_digest,coordinate_facts"): 1,
})

FORBIDDEN_IMPORT_ROOTS = frozenset({
    "gx_libs", "gx_bio_entity", "gx_meter_entity", "gx_struct_math", "gx_plugin_build",
})


def scan_gx_core_import_multiset(core_dir: Path) -> tuple[int, Counter[tuple[str, str]], list[tuple[str, str, int]]]:
    """AST-scan every .py file under core_dir (including function/branch bodies) for forbidden roots."""
    counts: Counter[tuple[str, str]] = Counter()
    locations: list[tuple[str, str, int]] = []
    files_scanned = 0
    for py_path in sorted(core_dir.rglob("*.py")):
        if "__pycache__" in py_path.parts:
            continue
        files_scanned += 1
        rel = str(py_path.relative_to(core_dir.parent))
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".", 1)[0] in FORBIDDEN_IMPORT_ROOTS:
                        key = f"import:{alias.name}"
                        counts[(rel, key)] += 1
                        locations.append((rel, key, node.lineno))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.split(".", 1)[0] in FORBIDDEN_IMPORT_ROOTS:
                    names = ",".join(sorted(a.name for a in node.names))
                    key = f"from:{mod}:{names}"
                    counts[(rel, key)] += 1
                    locations.append((rel, key, node.lineno))
    return files_scanned, counts, locations


def new_ast_import_violations(observed: Counter[tuple[str, str]], baseline: Counter[tuple[str, str]] = PINNED_11888D67_AST_MULTISET) -> dict[tuple[str, str], int]:
    """Return multiset entries exceeding baseline count (deletions are allowed; additions fail)."""
    excess = observed - baseline
    return dict(excess)


def _write_json(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


class Step18Phase6Stage61Tests(unittest.TestCase):
    def test_01_ast_import_multiset_gate_and_three_controls(self):
        """Pinned 11888d67 AST import multiset gate + blank-line PASS, duplicate FAIL, in-function FAIL."""
        files_scanned, observed, _ = scan_gx_core_import_multiset(HARNESS_ROOT / "gx_core")
        self.assertGreaterEqual(files_scanned, 362)
        violations = new_ast_import_violations(observed)
        self.assertEqual(violations, {}, f"Unexpected new gx_core domain/gx_libs imports: {violations}")
        # Zero .pyc inside plugins/
        self.assertEqual(list((HARNESS_ROOT / "plugins").rglob("*.pyc")), [])

        # Synthetic 3-control validation of the AST gate itself
        with tempfile.TemporaryDirectory() as td:
            sim_root = Path(td) / "gx-h"
            sim_core = sim_root / "gx_core/plugins"
            sim_core.mkdir(parents=True)
            cli_src = (HARNESS_ROOT / "gx_core/plugins/cli.py").read_text(encoding="utf-8")
            cli_copy = sim_core / "cli.py"

            # Control 1 (Positive): inserting blank lines/comments shifts line numbers only -> 0 violations
            cli_copy.write_text("\n\n# shifted lines only\n\n" + cli_src, encoding="utf-8")
            _, obs_blank, _ = scan_gx_core_import_multiset(sim_root / "gx_core")
            self.assertEqual(new_ast_import_violations(obs_blank), {})

            # Control 2 (Negative): duplicating an already-exempt import increases multiset count by +1 -> FAIL
            cli_copy.write_text(cli_src + "\nfrom gx_libs.gx_plugin_build.draft_promoter import add_command\n", encoding="utf-8")
            _, obs_dup, _ = scan_gx_core_import_multiset(sim_root / "gx_core")
            dup_viol = new_ast_import_violations(obs_dup)
            self.assertEqual(
                dup_viol,
                {("gx_core/plugins/cli.py", "from:gx_libs.gx_plugin_build.draft_promoter:add_command"): 1},
            )

            # Control 3 (Negative): adding an in-function domain import -> FAIL
            cli_copy.write_text(cli_src + "\ndef _sneaky():\n    import gx_meter_entity\n    return gx_meter_entity\n", encoding="utf-8")
            _, obs_fn, _ = scan_gx_core_import_multiset(sim_root / "gx_core")
            fn_viol = new_ast_import_violations(obs_fn)
            self.assertEqual(fn_viol, {("gx_core/plugins/cli.py", "import:gx_meter_entity"): 1})

    def test_02_draft_promoter_admission_alignment_and_fixtures_template(self):
        """draft_promoter.py emits admission-compatible fixtures_template (positive+negative numerical, optional error)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_in = _write_json(root / "series.json", {"values": [10.0, 20.0, 30.0]})
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-draft-align",
                    "research_effort": "quick",
                    "input_files": [{"role": "series", "path": str(f_in), "media_type": "application/json"}],
                },
            ) as s:
                brief = s.brief(s.lead)
                in_ref = brief["materials"][0]["artifact_ref"]
                # Run a clean pure-stdlib gx_python_transform using INPUTS / OUTPUT_PATH
                script = (
                    "import json\n"
                    "data = json.load(open(INPUTS[0]['path']))\n"
                    "vals = [float(x) for x in data['values']]\n"
                    "out = {'count': len(vals), 'mean': sum(vals) / len(vals)}\n"
                    "json.dump(out, open(OUTPUT_PATH, 'w'))\n"
                )
                tr = s.call(s.lead, "gx_python_transform", {
                    "inputs": [in_ref],
                    "code": script,
                    "output_filename": "summary.json",
                    "description": "Compute arithmetic mean of numeric series.",
                }, "tr-mean")
                self.assertIn("artifact_ref", tr, tr)
                # Seal the Run cleanly before exporting a verified project draft
                s.call(s.lead, "gx_close_run", {
                    "conclusion": "Arithmetic mean transform completed.",
                    "evidence_refs": [in_ref],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                }, "close-draft")
                s.advance()
                # Export verified project draft via project_drafts
                draft_doc = project_drafts.export_draft(
                    s.conn, s.run_id, tr["artifact_ref"], draft_id="mean-calc",
                )
                db_dir = Path(s.conn.execute("PRAGMA database_list").fetchone()[2]).parent
                draft_path = root / "drafts/mean-calc.json"
                project_drafts.write_draft_file(draft_doc, draft_path, db_dir)
                promo_dir = root / "promoted"
                res = draft_promoter.promote_draft(
                    s.conn, draft_path, promo_dir,
                    plugin_id="org.gx.test-mean-calc",
                    capability_id="test-mean-calc",
                    version="1.0.0",
                )
                self.assertIn(res["status"], ("PROMOTED_COMPILABLE", "READY_TO_COMPILE", "MANUAL_ADAPTER_REQUIRED"), res)
                todo = res["independent_controls_todo"]
                self.assertEqual(todo["known_answer_status"], "AUTHOR_REQUIRED")
                self.assertTrue(todo["source_output_excluded"])
                ft = todo["fixtures_template"]
                self.assertEqual(ft["schema"], "gx.plugin-fixtures/1")
                self.assertEqual(ft["capability"], "test-mean-calc@1")
                controls_list = [c["control"] for c in ft["cases"]]
                self.assertIn("positive", controls_list)
                self.assertIn("negative", controls_list)
                role_name = next(iter(ft["cases"][0]["inputs"]))

                # Fill independent author answers into template -> admission._fixtures ACCEPTS
                ft_filled = json.loads(json.dumps(ft))
                ft_filled["cases"][0]["inputs"] = {role_name: "pos.json"}
                ft_filled["cases"][0]["checks"] = [{"pointer": "/mean", "expected": 20.0, "abs_tol": 1e-6}]
                ft_filled["cases"][1]["inputs"] = {role_name: "neg.json"}
                ft_filled["cases"][1]["checks"] = [{"pointer": "/mean", "expected": 0.0, "abs_tol": 1e-6}]
                ft_filled["cases"][2]["inputs"] = {role_name: "bad.json"}
                ft_filled["cases"][2]["expected_error"]["stderr_contains"] = "KeyError"
                parsed = admission._fixtures(json.dumps(ft_filled).encode("utf-8"))
                self.assertEqual(len(parsed["cases"]), 3)

                # Removing negative control (keeping only positive + error) MUST be rejected by admission._fixtures
                ft_no_neg = {**ft_filled, "cases": [ft_filled["cases"][0], ft_filled["cases"][2]]}
                with self.assertRaises(ValueError) as cm:
                    admission._fixtures(json.dumps(ft_no_neg).encode("utf-8"))
                self.assertIn("positive and negative", str(cm.exception))

    def test_03_record_method_builder_v130_typed_spec_slot_map_and_controls(self):
        """org.gx.record-method-builder/1.3.0: zero regex parser, slot_positions match, typed spec,
        defaulted params omitted, role permutation, and forged same-bytes/diff-ref rejection."""
        pkg_dir = HARNESS_ROOT / "plugins/installed/org.gx.record-method-builder/1.3.0"
        plugin_src = (pkg_dir / "plugin.py").read_text(encoding="utf-8")
        for forbidden in ("import re", "_IN_PLACEHOLDER", "_declared_slot_positions"):
            self.assertNotIn(forbidden, plugin_src)
        derived = release_sync.derive_slot_positions(pkg_dir / "methods/run-record-coverage.json")
        stored = json.loads((pkg_dir / "slot_positions.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, {"cohort": 0, "evidence": 1, "spec": 2})
        self.assertEqual(stored, derived)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source_text = (
                "Record coverage specification: join distinct cohort records by string field id "
                "against evidence records with observed locator values."
            )
            f_src = root / "protocol.txt"
            f_src.write_text(source_text, encoding="utf-8")
            f_coh = _write_json(root / "cohort.json", {"records": [{"id": "A"}, {"id": "B"}, {"id": "C"}, {"id": "D"}]})
            f_ev = _write_json(root / "evidence.json", {
                "records": [
                    {"id": "A", "locator": "loc-1"},
                    {"id": "B", "locator": "loc-2"},
                    {"id": "C", "locator": ""},
                ]
            })
            with ResearchStudy(
                root / "ws",
                spec_updates={
                    "project": "p6-rmb-v130",
                    "research_effort": "quick",
                    "capability_collections": ["cpu_analysis"],
                    "input_files": [
                        {"role": "source", "path": str(f_src), "media_type": "text/plain"},
                        {"role": "cohort", "path": str(f_coh), "media_type": "application/json"},
                        {"role": "evidence", "path": str(f_ev), "media_type": "application/json"},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                mats = {m["role"]: m["artifact_ref"] for m in brief["materials"]}
                # 1) Omit all 5 defaulted parameters (only supply required source_quote!) -> tests v6_jobs:434!
                # 2) Pass permuted input role order [spec, evidence, cohort] into run-record-coverage@3!
                dec = s.call(s.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend",
                    "rationale": "Test derive@4 with omitted defaults and run@3 with reversed named roles.",
                    "evidence_refs": [mats["source"], mats["cohort"], mats["evidence"]],
                    "ops": [
                        {"op": "open_branch", "branch": "local:cov", "hypothesis": "Coverage check",
                         "budget_limits": {"job_submissions": 6, "cpu_seconds": 300}},
                        {"op": "add_node", "branch": "local:cov", "node": "local:d4",
                         "capability": "derive-record-coverage@4",
                         "inputs": [{"role": "source", "ref": mats["source"]}],
                         "parameters": {"source_quote": "join distinct cohort records by string field id"},
                         "depends_on": [], "question": "Calibrate spec with omitted defaults"},
                        {"op": "add_node", "branch": "local:cov", "node": "local:r3",
                         "capability": "run-record-coverage@3",
                         "inputs": [
                             {"role": "spec", "ref": "local:d4", "output": "method-spec.json"},
                             {"role": "evidence", "ref": mats["evidence"]},
                             {"role": "cohort", "ref": mats["cohort"]},
                         ],
                         "parameters": {}, "depends_on": ["local:d4"],
                         "question": "Execute coverage with permuted named roles"},
                    ],
                }}, "rmb-v130-ok")
                self.assertEqual(dec.get("task_status"), "ACCEPTED", dec)
                d4_done = s.settle(dec["aliases"]["local:d4"])
                r3_done = s.settle(dec["aliases"]["local:r3"])
                self.assertEqual(d4_done["status"], "SUCCEEDED", d4_done)
                self.assertEqual(r3_done["status"], "SUCCEEDED", r3_done)

                assets = ArtifactService(s.conn)
                d4_spec_ref = d4_done["result_ref"]
                self.assertEqual(assets.describe(d4_spec_ref).get("object_type"), "records.coverage_spec/1")
                cov_doc = assets.read_json(r3_done["result_ref"])
                self.assertEqual(cov_doc["execution_capability"], "run-record-coverage@3")
                self.assertEqual((cov_doc["numerator"], cov_doc["denominator"]), (2, 4))

                # 3) Same-bytes / diff-ref negative control: copy exact spec bytes via gx_python_transform
                #    and try passing it as 'spec' to run-record-coverage@3 -> MUST be rejected (no derive@4 producer receipt)!
                lead = s.next_actor("run")
                tr_forge = s.call(lead, "gx_python_transform", {
                    "inputs": [d4_spec_ref],
                    "code": (
                        "raw = open(INPUTS[0]['path'], 'rb').read()\n"
                        "open(OUTPUT_PATH, 'wb').write(raw)\n"
                    ),
                    "output_filename": "forged-spec.json",
                    "output_object_type": "records.coverage_spec/1",
                    "description": "Copy exact bytes of method-spec.json without derive-record-coverage@4 receipt.",
                }, "forge-spec")
                self.assertIn("artifact_ref", tr_forge, tr_forge)
                forged_ref = tr_forge["artifact_ref"]
                self.assertEqual(assets.describe(forged_ref)["sha256"], assets.describe(d4_spec_ref)["sha256"])
                self.assertNotEqual(forged_ref, d4_spec_ref)

                br_id = s.conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=? LIMIT 1", (s.run_id,)).fetchone()[0]
                with self.assertRaises(Exception) as cm_forge:
                    s.call(lead, "gx_decide_revision", {"decision": {
                        "mode": "amend",
                        "rationale": "Attempt binding forged same-bytes spec artifact.",
                        "evidence_refs": [forged_ref],
                        "ops": [
                            {"op": "add_node", "branch": br_id, "node": "local:r3_bad",
                             "capability": "run-record-coverage@3",
                             "inputs": [
                                 {"role": "cohort", "ref": mats["cohort"]},
                                 {"role": "evidence", "ref": mats["evidence"]},
                                 {"role": "spec", "ref": forged_ref},
                             ],
                             "parameters": {}, "depends_on": [],
                             "question": "Must reject forged spec"},
                        ],
                    }}, "rmb-v130-forged")
                # Even if gx_decide_revision returns a rejected dict instead of raising, verify rejection!
                if cm_forge.exception is None:
                    self.fail("Expected forged spec binding to be rejected")

    def test_04_publication_discovery_v130_typed_slots_and_offline_boundary(self):
        """org.gx.publication-discovery/1.3.0 (@4): typed candidate_set vs search_snapshot separation & zero-network replay."""
        pkg_dir = HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.3.0"
        q_man = json.loads((pkg_dir / "methods/literature-query.json").read_text(encoding="utf-8"))["manifest"]
        p_man = json.loads((pkg_dir / "methods/literature-page.json").read_text(encoding="utf-8"))["manifest"]
        o_man = json.loads((pkg_dir / "methods/literature-original.json").read_text(encoding="utf-8"))["manifest"]

        # Verify minimal cross-edge object_types declared cleanly
        self.assertEqual(q_man["applicable_domain"]["gx.method_contract/1"]["output_slots"], {
            "candidates.json": {"object_type": "literature.candidate_set/1"},
            "search-snapshot.json": {"object_type": "literature.search_snapshot/1"},
        })
        self.assertEqual(p_man["applicable_domain"]["gx.method_contract/1"]["input_slots"], {
            "snapshot": {"object_type": "literature.search_snapshot/1"},
        })
        self.assertEqual(o_man["applicable_domain"]["gx.method_contract/1"]["input_slots"], {
            "candidates": {"object_type": "literature.candidate_set/1"},
        })

        # Cross-edge type separation via host contract APIs: swapping candidate_set <-> search_snapshot FAILS!
        q_outs = cap_contract.manifest_output_object_types(q_man)
        p_ins = cap_contract.manifest_input_object_types(p_man)
        o_ins = cap_contract.manifest_input_object_types(o_man)
        self.assertTrue(cap_contract.object_types_compatible(q_outs["search-snapshot.json"], p_ins["snapshot"]))
        self.assertFalse(cap_contract.object_types_compatible(q_outs["candidates.json"], p_ins["snapshot"]))
        self.assertTrue(cap_contract.object_types_compatible(q_outs["candidates.json"], o_ins["candidates"]))
        self.assertFalse(cap_contract.object_types_compatible(q_outs["search-snapshot.json"], o_ins["candidates"]))

        # Zero-network execution mocking strictly at the download boundary (query -> page replay -> original JATS)
        installed = HARNESS_ROOT / "plugins/installed"
        wrapper = runpy.run_path(str(pkg_dir / "methods/publications.py"))
        base = wrapper["load_reader"](installed / "org.gx.scholarly-sources/1.0.0/methods/scholarly.py", wrapper["SOURCES_SHA"])
        pages = wrapper["load_reader"](installed / "org.gx.scholarly-pages/1.1.0/methods/windows.py", wrapper["PAGES_SHA"])

        epmc_body = {
            "hitCount": 1,
            "nextCursorMark": "cursor2",
            "resultList": {
                "result": [{
                    "id": "12345678",
                    "pmcid": "PMC9876543",
                    "doi": "10.1000/test.2026",
                    "title": "Deterministic Energy Balance Test Study",
                    "journalTitle": "Test J",
                    "pubYear": "2026",
                    "isOpenAccess": "Y",
                    "inEPMC": "Y",
                }]
            },
        }
        crossref_body = {"message": {"items": [], "total-results": 0}}
        jats_xml = (
            b"<article><front><article-meta><article-id pub-id-type='pmcid'>PMC9876543</article-id>"
            b"<title-group><article-title>Deterministic Energy Balance Test Study</article-title></title-group>"
            b"</article-meta></front><body><sec><title>Methods</title><p>Offline verified JATS body.</p></sec></body></article>"
        )

        def fake_download(url: str) -> bytes:
            if "europepmc" in url and "fullTextXML" in url:
                return jats_xml
            if "europepmc" in url:
                return json.dumps(epmc_body).encode("utf-8")
            if "crossref.org" in url:
                return json.dumps(crossref_body).encode("utf-8")
            raise AssertionError(f"Unexpected network URL: {url}")

        # 1) Query via mocked download boundary -> produces candidates + snapshot
        cands, snap = pages["discover"](base, {"schema": pages["REQUEST"]}, "deterministic energy balance", "first", download=fake_download)
        self.assertEqual(cands["unique_count"], 1)
        self.assertIn("PMC9876543", cands["candidates"][0]["fetchable_pmcids"])

        # 2) Replay strictly offline (zero calls to download!)
        cands_rep, snap_rep = pages["discover"](
            base, snap, "deterministic energy balance", "replay",
            download=lambda u: self.fail(f"Replay must not hit network: {u}"),
        )
        self.assertEqual(snap_rep, snap)
        self.assertEqual(cands_rep["unique_count"], 1)

        # 3) Original JATS acquisition via mocked download boundary verifies PMCID & exact digest
        xml_bytes, acq_doc = base["fetch"](cands, "PMC9876543", download=fake_download)
        self.assertEqual(xml_bytes, jats_xml)
        self.assertEqual(acq_doc["source"], "EuropePMC:PMC9876543")
        self.assertEqual(acq_doc["sha256"], hashlib.sha256(jats_xml).hexdigest())

    def test_05_meter_canonical_single_source_three_negative_controls_and_archived_120_replay(self):
        """Canonical meter_object.py sync, reader_loader dedup, 3 failing negative controls, and archived 1.2.0 pin replay."""
        # 1) Live check passes & reader_loader dedup confirmed (zero duplicate _load_verified_reader)
        live_res = release_sync.sync_meter_release(HARNESS_ROOT, check_only=True)
        self.assertTrue(live_res["ok"], live_res)
        audit_121 = HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1/scripts"
        for script_name in ("ingest_telemetry.py", "evaluate_balance.py"):
            src = (audit_121 / script_name).read_text(encoding="utf-8")
            self.assertNotIn("def _load_verified_reader", src)
            self.assertIn("reader_loader.py", src)

        # 2) Isolated harness copy: double-sync determinism + 3 failing negative controls!
        with tempfile.TemporaryDirectory() as td:
            sim_h = Path(td) / "gx-h"
            for rel in (
                "gx_libs/gx_meter_entity",
                "plugins/installed/org.gx.meter-energy-audit/1.2.1",
                "plugins/installed/org.gx.meter-energy-verifier/1.1.0",
            ):
                shutil.copytree(HARNESS_ROOT / rel, sim_h / rel, ignore=shutil.ignore_patterns("__pycache__"))
            (sim_h / "config").mkdir(parents=True)
            shutil.copy2(HARNESS_ROOT / "config/workflow_packages.json", sim_h / "config/workflow_packages.json")

            # Double-sync byte determinism
            r1 = release_sync.sync_meter_release(sim_h, check_only=False, allow_update_shipped=True)
            r2 = release_sync.sync_meter_release(sim_h, check_only=False, allow_update_shipped=True)
            self.assertTrue(r1["ok"] and r2["ok"])
            self.assertEqual(r1["audit_digest"], r2["audit_digest"])
            self.assertEqual(r1["verifier_digest"], r2["verifier_digest"])

            canonical_p = sim_h / "gx_libs/gx_meter_entity/meter_object.py"
            audit_reader_p = sim_h / "plugins/installed/org.gx.meter-energy-audit/1.2.1/scripts/meter_object.py"
            verifier_reader_p = sim_h / "plugins/installed/org.gx.meter-energy-verifier/1.1.0/meter_object.py"
            orig_reader = canonical_p.read_bytes()

            # Negative Control (a): mutate canonical source without sync -> release_sync --check FAILS
            canonical_p.write_bytes(orig_reader + b"\n# canonical edit without sync\n")
            res_a = release_sync.sync_meter_release(sim_h, check_only=True)
            self.assertFalse(res_a["ok"])
            self.assertTrue(any("differs from canonical" in p for p in res_a["problems"]), res_a)
            canonical_p.write_bytes(orig_reader)

            # Negative Control (b): tamper ONLY audit/1.2.1/scripts/meter_object.py -> BOTH provider pin AND reader_loader FAIL
            audit_reader_p.write_bytes(orig_reader + b"\n# tampered audit copy\n")
            res_b = release_sync.sync_meter_release(sim_h, check_only=True)
            self.assertFalse(res_b["ok"])
            self.assertTrue(any("pin mismatch for org.gx.meter-energy-audit/1.2.1" in p for p in res_b["problems"]), res_b)
            loader_ns = runpy.run_path(str(sim_h / "plugins/installed/org.gx.meter-energy-audit/1.2.1/scripts/reader_loader.py"))
            with self.assertRaises(RuntimeError) as cm_b:
                loader_ns["load_verified_reader"]()
            self.assertIn("SHA-256 mismatch", str(cm_b.exception))
            audit_reader_p.write_bytes(orig_reader)

            # Negative Control (c): tamper ONLY verifier/1.1.0/meter_object.py -> verifier pin FAILS while audit pin stays OK
            verifier_reader_p.write_bytes(orig_reader + b"\n# tampered verifier copy\n")
            res_c = release_sync.sync_meter_release(sim_h, check_only=True)
            self.assertFalse(res_c["ok"])
            self.assertTrue(any("pin mismatch for org.gx.meter-energy-verifier/1.1.0" in p for p in res_c["problems"]), res_c)
            self.assertFalse(any("pin mismatch for org.gx.meter-energy-audit/1.2.1" in p for p in res_c["problems"]), res_c)
            self.assertEqual(res_c["audit_digest"], r1["audit_digest"])

        # 3) Offline historical pin replay of archived org.gx.meter-energy-audit/1.2.0
        wp = json.loads((HARNESS_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        active_paths = {row["path"] for row in wp.get("plugins", [])}
        archived_map = {row["path"]: row["sha256"] for row in wp.get("archived_plugins", [])}
        self.assertNotIn("org.gx.meter-energy-audit/1.2.0", active_paths)
        self.assertIn("org.gx.meter-energy-audit/1.2.1", active_paths)
        expected_120_sha = "0c80f744f0581f55e994191d7e770a67218c5845c90b5276182d1005bd098a4e"
        self.assertEqual(archived_map.get("org.gx.meter-energy-audit/1.2.0"), expected_120_sha)
        # Verify exact archived package digest on disk & offline load via explicit pin!
        dir_120 = HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.0"
        self.assertEqual(plugin_catalog.package_digest(dir_120), expected_120_sha)
        verifier_sha = next(
            row["sha256"] for row in wp.get("plugins", [])
            if row["path"] == "org.gx.meter-energy-verifier/1.1.0"
        )
        pin_120 = plugin_catalog.Pin("org.gx.meter-energy-audit", "1.2.0", expected_120_sha)
        pin_ver = plugin_catalog.Pin("org.gx.meter-energy-verifier", "1.1.0", verifier_sha)
        reg_120 = plugin_loader.bootstrap(
            selected=[pin_120],
            frozen_closure=[pin_120, pin_ver],
        )
        self.assertEqual(reg_120.failures, {})
        loaded_120 = reg_120.get("org.gx.meter-energy-audit", "1.2.0", digest=expected_120_sha)
        self.assertEqual(loaded_120.pin.digest, expected_120_sha)

        # 4) Codex M5 reinstall ambiguity & release_sync write-mode guard:
        #    (a) Even if 1.2.0 is moved back into active plugins, archived_methods retires its @3 capabilities
        #        so new goals unambiguously select 1.2.1 while historical pins replay 1.2.0!
        from gx_core.plugins import goal as goal_plugins
        self.assertIn("org.gx.meter-energy-audit/1.2.0", wp.get("archived_methods") or {})
        self.assertEqual(
            sorted(wp["archived_methods"]["org.gx.meter-energy-audit/1.2.0"]),
            ["meter-energy-balance@3", "meter-telemetry-ingest@3"],
        )
        with tempfile.TemporaryDirectory(prefix="gx_reinstall_120_") as td:
            re_wp = json.loads(json.dumps(wp))
            re_wp["plugins"].append({"path": "org.gx.meter-energy-audit/1.2.0", "sha256": expected_120_sha})
            re_wp["archived_plugins"] = [r for r in re_wp.get("archived_plugins", []) if r.get("path") != "org.gx.meter-energy-audit/1.2.0"]
            re_wp_path = _write_json(Path(td) / "workflow_packages.json", re_wp)
            cat_re = plugin_catalog.Catalog(HARNESS_ROOT / "plugins/installed", re_wp_path)
            self.assertTrue(cat_re.method_archived(("org.gx.meter-energy-audit", "1.2.0"), "meter-telemetry-ingest@3"))
            self.assertTrue(cat_re.method_archived(("org.gx.meter-energy-audit", "1.2.0"), "meter-energy-balance@3"))
            self.assertFalse(cat_re.method_archived(("org.gx.meter-energy-audit", "1.2.1"), "meter-telemetry-ingest@3"))
            pin_121 = plugin_catalog.Pin(
                "org.gx.meter-energy-audit", "1.2.1",
                next(r["sha256"] for r in wp["plugins"] if r["path"] == "org.gx.meter-energy-audit/1.2.1"),
            )
            cand_rows = [
                (pin_120, {"meter-telemetry-ingest@3": "methods/meter-telemetry-ingest.json", "meter-energy-balance@3": "methods/meter-energy-balance.json"}, False, set()),
                (pin_121, {"meter-telemetry-ingest@3": "methods/meter-telemetry-ingest.json", "meter-energy-balance@3": "methods/meter-energy-balance.json"}, False, set()),
            ]
            # New goal without explicit plugin selects 1.2.1 unambiguously (zero dual-provider error!)
            chosen_new = goal_plugins._select_matching_providers(
                ["meter-telemetry-ingest@3", "meter-energy-balance@3"], (), cand_rows,
                catalog=cat_re, saved={}, module_providers=(),
            )
            self.assertEqual(chosen_new["meter-telemetry-ingest@3"][0].version, "1.2.1")
            self.assertEqual(chosen_new["meter-energy-balance@3"][0].version, "1.2.1")
            # Historical saved digest pin for 1.2.0 still selects 1.2.0 cleanly when pinned explicitly!
            chosen_old = goal_plugins._select_matching_providers(
                ["meter-telemetry-ingest@3"], [("org.gx.meter-energy-audit", "1.2.0")], cand_rows[:1],
                catalog=cat_re, saved={"meter-telemetry-ingest@3": expected_120_sha}, module_providers=(),
            )
            self.assertEqual(chosen_old["meter-telemetry-ingest@3"][0].version, "1.2.0")

        #    (b) release_sync write mode refuses to mutate already-pinned shipped packages without --allow-update-shipped!
        with self.assertRaisesRegex(ValueError, "Refusing to mutate already-pinned shipped"):
            release_sync.sync_meter_release(HARNESS_ROOT, check_only=False)

        #    (c) Codex R02 §1: unreleased 1.2.2 / 1.1.1 canonical-edit -> sync updates gx.method_contract/1.verifier.digest
        #        before computing audit digest, AND restoring stale verifier digest causes check_only=True to FAIL!
        with tempfile.TemporaryDirectory(prefix="gx_release_sync_unreleased_") as td:
            sim_u = Path(td)
            shutil.copytree(HARNESS_ROOT / "gx_libs/gx_meter_entity", sim_u / "gx_libs/gx_meter_entity", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.2.1", sim_u / "plugins/installed/org.gx.meter-energy-audit/1.2.2", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-verifier/1.1.0", sim_u / "plugins/installed/org.gx.meter-energy-verifier/1.1.1", ignore=shutil.ignore_patterns("__pycache__"))
            (sim_u / "config").mkdir(parents=True)
            shutil.copy2(HARNESS_ROOT / "config/workflow_packages.json", sim_u / "config/workflow_packages.json")
            # Edit canonical meter_object.py (adding 1 comment line) -> sync unreleased 1.2.2 / 1.1.1 WITHOUT allow_update_shipped!
            can_p = sim_u / "gx_libs/gx_meter_entity/meter_object.py"
            can_p.write_bytes(can_p.read_bytes() + b"\n# unreleased 1.2.2 canonical bump\n")
            sync_u = release_sync.sync_meter_release(sim_u, audit_version="1.2.2", verifier_version="1.1.1", check_only=False)
            self.assertTrue(sync_u["ok"], sync_u)
            bal_man_p = sim_u / "plugins/installed/org.gx.meter-energy-audit/1.2.2/methods/meter-energy-balance.json"
            bal_doc = json.loads(bal_man_p.read_text(encoding="utf-8"))
            vdecl = bal_doc["manifest"]["applicable_domain"]["gx.method_contract/1"]["verifier"]
            self.assertEqual(vdecl["id"], "org.gx.meter_energy.conservation_verifier/2")
            self.assertEqual(vdecl["digest"], sync_u["verifier_digest"])
            self.assertNotEqual(vdecl["digest"], verifier_sha)
            self.assertEqual(
                plugin_catalog.package_digest(sim_u / "plugins/installed/org.gx.meter-energy-audit/1.2.2"),
                sync_u["audit_digest"],
            )
            self.assertTrue(release_sync.sync_meter_release(sim_u, audit_version="1.2.2", verifier_version="1.1.1", check_only=True)["ok"])
            # Backfill stale 1.1.0 verifier digest into meter-energy-balance.json -> check_only=True MUST FAIL!
            bal_doc["manifest"]["applicable_domain"]["gx.method_contract/1"]["verifier"]["digest"] = verifier_sha
            bal_man_p.write_text(json.dumps(bal_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            stale_chk = release_sync.sync_meter_release(sim_u, audit_version="1.2.2", verifier_version="1.1.1", check_only=True)
            self.assertFalse(stale_chk["ok"])
            self.assertTrue(any("gx.method_contract/1.verifier.digest mismatch" in p for p in stale_chk["problems"]), stale_chk)

    def test_06_exp_c_m1_unseen_method_onboarding_and_ephemeral_contrast(self):
        """Exp C (M1): unseen plain numeric statistical method (weighted-trimmed-mean@1) onboarded via
        single-script GX_METHOD_SPEC -> thin_compiler -> real admission.admit -> catalog -> clean rebuild,
        contrasted with ephemeral gx_python_transform (0 plugin registration)."""
        method_script = '''"""Weighted trimmed mean estimator for paired (value, weight) numeric observations."""
import argparse
import json
from pathlib import Path
import sys

GX_METHOD_SPEC = {
    "id": "org.gx.expc-weighted-trimmed-mean",
    "version": "1.0.0",
    "description": "Compute deterministic weighted trimmed mean with explicit observation count.",
    "labels": {"gx_capability_collections": "cpu_analysis"},
    "capability_id": "weighted-trimmed-mean",
    "capability_version": "1",
    "argv_template": [
        "{env.python}", "-I", "-B", "{entry_script}",
        "--in", "{in.observations}",
        "--trim-fraction={param.trim_fraction}",
        "--out", "{out.dir}",
    ],
    "outputs": [{"name": "summary.json", "kind": "file:statistical_summary", "nature": "analysis", "required": True, "media_type": "application/json"}],
    "method_card": {
        "family": "robust_location_estimator",
        "objective": "Estimate weighted trimmed mean after discarding symmetric extreme observations.",
        "mechanism": "Sort finite (value, weight) rows by value, drop floor(n * trim_fraction) from each tail, return weighted mean.",
        "estimator": "Exact deterministic weighted average over trimmed interior rows.",
        "training_data_lineage": "Pure standard-library arithmetic; no trained model.",
    },
    "contract": {
        "parameter_specs": {
            "trim_fraction": {"type": "float", "min": 0.0, "max": 0.45, "description": "Fraction trimmed from each tail."},
        },
    },
    "parameter_defaults": {"trim_fraction": 0.1},
    "limitations": "Requires at least 3 finite positive-weight observations after trimming.",
}

def compute(rows, trim_fraction):
    if not isinstance(rows, list) or len(rows) < 3:
        raise ValueError("observations must contain at least 3 rows")
    parsed = sorted((float(r["value"]), float(r["weight"])) for r in rows)
    if any(w <= 0 for _, w in parsed):
        raise ValueError("all weights must be strictly positive")
    k = int(len(parsed) * float(trim_fraction))
    core = parsed[k: len(parsed) - k] if k > 0 else parsed
    if not core:
        raise ValueError("trim_fraction removed all observations")
    w_sum = sum(w for _, w in core)
    return {
        "n_total": len(parsed),
        "n_kept": len(core),
        "trimmed_each_side": k,
        "weighted_trimmed_mean": sum(v * w for v, w in core) / w_sum,
    }

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--in", dest="inp", required=True)
    p.add_argument("--trim-fraction", type=float, default=0.1)
    p.add_argument("--out", required=True)
    args = p.parse_args()
    doc = json.loads(Path(args.inp).read_text(encoding="utf-8"))
    out = compute(doc.get("observations"), args.trim_fraction)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\\n", encoding="utf-8")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
'''
        with tempfile.TemporaryDirectory(prefix="gx_expc_m1_") as td:
            root = Path(td)
            src_py = root / "weighted_trimmed_mean.py"
            src_py.write_text(method_script, encoding="utf-8")

            # 1) Compile twice -> prove deterministic package digest
            pkg_a = root / "compiled_a"
            pkg_b = root / "compiled_b"
            c_a = thin_compiler.compile_package(src_py, pkg_a)
            c_b = thin_compiler.compile_package(src_py, pkg_b)
            self.assertEqual(c_a["sha256"], c_b["sha256"])

            # 2) Real staged admission via gx_core.plugins.admission.admit (author-supplied independent fixtures!)
            fix_dir = root / "fixtures"
            fix_dir.mkdir()
            # Positive: sorted values [1, 10, 12, 14, 1000] with trim=0.2 -> k=1 -> interior (10,w=1),(12,w=2),(14,w=1) -> (10+24+14)/4 = 12.0
            _write_json(fix_dir / "pos.json", {"observations": [
                {"value": 1000.0, "weight": 10.0},
                {"value": 10.0, "weight": 1.0},
                {"value": 12.0, "weight": 2.0},
                {"value": 14.0, "weight": 1.0},
                {"value": 1.0, "weight": 5.0},
            ]})
            # Negative control (numeric, exit 0): trim=0.0 keeps extreme 1000.0 (w=10) -> (5+10+24+14+10000)/19 = 10053/19 = 529.1052631578947
            _write_json(fix_dir / "neg.json", {"observations": [
                {"value": 1000.0, "weight": 10.0},
                {"value": 10.0, "weight": 1.0},
                {"value": 12.0, "weight": 2.0},
                {"value": 14.0, "weight": 1.0},
                {"value": 1.0, "weight": 5.0},
            ]})
            # Error control (non-zero exit): non-positive weight
            _write_json(fix_dir / "err.json", {"observations": [
                {"value": 1.0, "weight": -1.0}, {"value": 2.0, "weight": 1.0}, {"value": 3.0, "weight": 1.0},
            ]})
            fixtures_path = _write_json(fix_dir / "controls.json", {
                "schema": "gx.plugin-fixtures/1",
                "capability": "weighted-trimmed-mean@1",
                "cases": [
                    {
                        "id": "pos_trim_20pct", "control": "positive",
                        "inputs": {"observations": "pos.json"}, "parameters": {"trim_fraction": 0.2},
                        "output": "summary.json",
                        "checks": [
                            {"pointer": "/weighted_trimmed_mean", "expected": 12.0, "abs_tol": 1e-9},
                            {"pointer": "/n_kept", "expected": 3, "abs_tol": 0},
                        ],
                    },
                    {
                        "id": "neg_no_trim_outlier_dominates", "control": "negative",
                        "inputs": {"observations": "neg.json"}, "parameters": {"trim_fraction": 0.0},
                        "output": "summary.json",
                        "checks": [
                            {"pointer": "/weighted_trimmed_mean", "expected": 10053.0 / 19.0, "abs_tol": 1e-6},
                            {"pointer": "/n_kept", "expected": 5, "abs_tol": 0},
                        ],
                    },
                    {
                        "id": "err_nonpositive_weight", "control": "error",
                        "inputs": {"observations": "err.json"}, "parameters": {"trim_fraction": 0.1},
                        "expected_error": {"stderr_contains": "strictly positive"},
                    },
                ],
            })
            # Admit into isolated temp catalog root (NEVER mutates site plugins/installed!)
            iso_plugins = root / "iso_plugins"
            iso_plugins.mkdir()
            iso_wp = _write_json(root / "iso_workflow_packages.json", {"plugins": []})
            admit_res = admission.admit(
                pkg_a, c_a["sha256"], fixtures_path, iso_plugins, iso_wp, install=True
            )
            self.assertTrue(admit_res["passed"], admit_res)
            self.assertEqual(len(admit_res["cases"]), 3)
            self.assertTrue(all(case["passed"] for case in admit_res["cases"]))

            # 3) Measure M1 hand-written onboarding LOC vs paired standard formatted legacy package LOC
            #    (canonical_json in compiled output is 1-line compact JSON, so format JSON at standard indent=2
            #    matching every hand-written package in plugins/installed/, and report algorithm + glue separately!)
            handwritten_total_loc = len([ln for ln in method_script.splitlines() if ln.strip()])
            spec_block_loc = len([
                ln for ln in method_script.split("GX_METHOD_SPEC = ", 1)[1].split("\n\ndef compute", 1)[0].splitlines()
                if ln.strip()
            ])
            legacy_boilerplate_loc = 0
            for p in sorted(pkg_a.rglob("*")):
                if not p.is_file():
                    continue
                rel = str(p.relative_to(pkg_a))
                if rel == "scripts/weighted_trimmed_mean.py":
                    continue
                if p.suffix == ".json":
                    pretty = json.dumps(json.loads(p.read_text(encoding="utf-8")), indent=2, sort_keys=True)
                    legacy_boilerplate_loc += len([ln for ln in pretty.splitlines() if ln.strip()])
                else:
                    legacy_boilerplate_loc += len([ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()])
            reduction_pct = 100.0 * (legacy_boilerplate_loc - spec_block_loc) / legacy_boilerplate_loc
            self.assertGreaterEqual(
                reduction_pct, 30.0,
                f"Expected >=30% onboarding boilerplate LOC reduction, got {reduction_pct:.1f}% "
                f"(thin_spec={spec_block_loc}, legacy_boilerplate={legacy_boilerplate_loc}, total={handwritten_total_loc})",
            )

            # 4) Ephemeral contrast: gx_python_transform runs the same estimator with 0 catalog plugin registration!
            before_installed = len(catalog_index.installed_methods())
            with ResearchStudy(
                root / "ephem_ws",
                spec_updates={
                    "project": "p6-expc-ephemeral",
                    "research_effort": "quick",
                    "input_files": [{"role": "observations", "path": str(fix_dir / "pos.json"), "media_type": "application/json"}],
                },
            ) as s:
                obs_ref = s.brief(s.lead)["materials"][0]["artifact_ref"]
                tr = s.call(s.lead, "gx_python_transform", {
                    "inputs": [obs_ref],
                    "code": (
                        "import json\n"
                        "rows = json.load(open(INPUTS[0]['path']))['observations']\n"
                        "s = sorted((float(r['value']), float(r['weight'])) for r in rows)[1:-1]\n"
                        "val = sum(v*w for v, w in s) / sum(w for _, w in s)\n"
                        "json.dump({'weighted_trimmed_mean': val}, open(OUTPUT_PATH, 'w'))\n"
                    ),
                    "output_filename": "ephemeral_mean.json",
                    "description": "Ephemeral one-off weighted trimmed mean without catalog registration.",
                }, "ephem-wtm")
                self.assertIn("artifact_ref", tr, tr)
                ephem_doc = ArtifactService(s.conn).read_json(tr["artifact_ref"])
                self.assertAlmostEqual(ephem_doc["weighted_trimmed_mean"], 12.0, places=9)
            self.assertEqual(len(catalog_index.installed_methods()), before_installed)


if __name__ == "__main__":
    unittest.main()
