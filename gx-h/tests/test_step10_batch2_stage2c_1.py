"""Step 10 Batch 2 · Stage 2C.1 Acceptance Tests.

Covers:
1. 1A Pure-AST compiler security & compile-time `parameter_specs` / `summary_projection` validation
   (duplicate assignments, duplicate dict keys, non-literals, signed numerics, strict type whitelist,
   `project()` XOR `summary_projection` mutual exclusion).
2. Benchmark 1a (`org.gx.meter-energy-audit@1.0.0`): byte-exact `digest_files` match vs independently
   hand-written canonical golden package, cross-cwd/tmp/HOME two-build reproducibility, standalone spec
   exclusion, exact `portable_digest` parity, and real workflow execution.
3. Declarative `parameter_specs` fail-closed funnel (`launch_plan` + exact 5-caller grep verification,
   only `review.py` & `ladder.py` exempt), byte-identical refusal reasons across preflight (`v6_jobs`,
   `v6_recipes`, post-bind) and `launch_plan`, effective params passed to adapters (`jobs/service.py` &
   `jobs/applicability.py`), and unified public detail projection across pre/post authorization, Lead &
   Module, `_public_card` publish/re-read hash stability, and zero first-screen leakage.
4. Benchmark 1b (`org.gx.sensor-drift-calibration@1.0.0`): 2nd independent author compiled with frozen
   1A compiler (0 edits to `gx_core` / `thin_compiler.py`), zero-execution file-writing sentinel across
   compile -> index -> cold query -> digest -> verify -> verify-catalog, real `plugins.admission.admit`
   (`install=False`) passing both outputs' positive/negative controls + real `nonzero_exit` `stderr`,
   illegal param pre-refusal (0 compute), Lead `gx_decide_revision` 5-state + default-free `-1.2` +
   `summary_projection` on primary `drift-diagnostics.json`, AND inverse-order negative control.
5. Benchmark 3 (isolated `org.gx.biophys-filter@1.5.0` / `rosetta-interface-filter@6`): 0 hand-written
   `project()`, byte-identical `v6_goal._brief` `canonical_json` summary vs `@1.4.0`, non-matching pass-
   through, 32,768 vs 32,769 B boundary, historical `manifest_sha256` re-render after uninstalling `@1.5.0`
   AND before/after installing `@1.6.0` (`@7`), `CapabilityNotApproved` & `ContentHashMismatch` honest
   `unavailable` without newer-version fallback, and Four-Zero invariants.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch_op
from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import (
    contract as capability_contract,
    environments,
    ladder as cap_ladder,
    manifest as cap_manifest,
    registry as cap_registry,
    review as cap_review,
    shipped,
)
from gx_core.domain import ids
from gx_core.errors import CapabilityNotApproved, ContentHashMismatch, SchemaInvalid
from gx_core.jobs import adapter as job_adapter, applicability as job_applicability, service as job_service
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    cli,
    harness_policy,
    v62_catalog,
    v62_native,
    v6_goal,
    v6_jobs,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import records, store
from gx_core.plugins import admission, catalog as plugin_catalog, catalog_invariants, goal as goal_plugins, loader as plugin_loader, static_catalog_index
from gx_libs.gx_plugin_build import thin_compiler

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
FIXTURES = GX_H / "tests" / "fixtures"
METER_SPEC = FIXTURES / "step10_stage2c_1_meter_spec" / "spec_meter_energy_audit.py"
METER_GOLDEN = FIXTURES / "step10_stage2c_1_meter_golden"
SENSOR_DIR = FIXTURES / "step10_stage2c_1_sensor_drift"
SENSOR_SCRIPT = SENSOR_DIR / "sensor_drift_calibration.py"
SENSOR_CONTROLS = SENSOR_DIR / "controls.json"

EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
EXPECTED_STATIC_INDEX_SHA256 = "a21ebaa824b10160273278f9120151e19b480b17551ce3efd5f3f1c296917c8d"


def _build_isolated_station(work_root: Path, extra_packages: list[tuple[Path, str]]) -> tuple[Path, Path, Path]:
    """Create a self-contained isolated GX station with `extra_packages` installed (zero mutation to repo)."""
    home = work_root / "gx-h"
    shutil.copytree(GX_H / "config", home / "config", ignore=shutil.ignore_patterns(".plugin-install.lock"))
    shutil.copytree(GX_H / "gx_core", home / "gx_core", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("gx_libs", "contracts", "adapters"):
        (home / name).symlink_to(GX_H / name, target_is_directory=True)
    install_root = home / "plugins" / "installed"
    wp_path = home / "config" / "workflow_packages.json"
    wp = json.loads(wp_path.read_text(encoding="utf-8"))
    # Copy installed plugins cleanly (physical directories so plugin loader's symlink guard passes across filesystems)
    shutil.copytree(GX_H / "plugins" / "installed", install_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for src_dir, expected_sha in extra_packages:
        files = plugin_catalog.read_package(src_dir)
        actual_sha = plugin_catalog.digest_files(files)
        assert actual_sha == expected_sha, f"digest mismatch: {actual_sha} != {expected_sha}"
        pmeta = json.loads(files["gx_plugin.json"].decode("utf-8"))
        rel = f"{pmeta['id']}/{pmeta['version']}"
        dest = install_root / rel
        if dest.exists():
            shutil.rmtree(dest)
        for rel_f, data in files.items():
            t = dest / rel_f
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_bytes(data)
        rec = {"path": rel, "sha256": expected_sha}
        wp["plugins"] = [r for r in wp["plugins"] if r.get("path") != rel]
        wp["plugins"].append(rec)
    wp_path.write_text(json.dumps(wp, indent=2) + "\n", encoding="utf-8")
    # Remove stale static index in isolated station so live snapshot reads isolated station cleanly
    s_idx = home / "config" / "static_catalog_index.json"
    if s_idx.exists():
        s_idx.unlink()
    return home, install_root, wp_path


class TestStage2C1ThinCompilerAndContracts(unittest.TestCase):
    def test_01_ast_compiler_security_and_parameter_specs_compile_time_checks(self):
        """1A AST security (full walk, duplicate keys/assignments, non-literals, signed numerics) + strict parameter_specs & mutual exclusion."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1) Signed numeric literals permitted (-10.0, +5), function-local GX_METHOD_SPEC ignored,
            #    while module-scope conditional/augmented/delete/duplicate/non-literal/bool-unary are rejected!
            good_py = td_path / "good_signed.py"
            good_py.write_text(
                "GX_METHOD_SPEC = {'a': -10.0, 'b': +5, 'c': [-1.2, 0, True, None]}\n"
                "def helper():\n"
                "    GX_METHOD_SPEC = {'local_only': 999}\n"
                "    return GX_METHOD_SPEC\n",
                encoding="utf-8",
            )
            parsed = thin_compiler.extract_method_spec(good_py)
            self.assertEqual(parsed, {"a": -10.0, "b": 5, "c": [-1.2, 0, True, None]})

            bad_ast_cases = {
                "missing_spec": "X = 1\n",
                "duplicate_top_level": "GX_METHOD_SPEC = {'a': 1}\nGX_METHOD_SPEC = {'a': 2}\n",
                "duplicate_top_level_ann": "GX_METHOD_SPEC: dict = {'a': 1}\nGX_METHOD_SPEC = {'a': 2}\n",
                "conditional_rebinding": "GX_METHOD_SPEC = {'a': 1}\nif True:\n    GX_METHOD_SPEC = {'a': 2}\n",
                "augmented_rebinding": "GX_METHOD_SPEC = {'a': 1}\nGX_METHOD_SPEC += {'b': 2}\n",
                "delete_rebinding": "GX_METHOD_SPEC = {'a': 1}\ndel GX_METHOD_SPEC\n",
                "duplicate_dict_key": "GX_METHOD_SPEC = {'a': 1, 'a': 2}\n",
                "nested_duplicate_dict_key": "GX_METHOD_SPEC = {'outer': {'x': 1, 'x': 2}}\n",
                "call_expr": "GX_METHOD_SPEC = {'a': __import__('os').system('echo bad')}\n",
                "binop_expr": "GX_METHOD_SPEC = {'a': 1 + 2}\n",
                "fstring_expr": "GX_METHOD_SPEC = {'a': f'hello'}\n",
                "var_ref": "V = 1\nGX_METHOD_SPEC = {'a': V}\n",
                "dict_unpack": "GX_METHOD_SPEC = {**{'a': 1}}\n",
                "unary_bool": "GX_METHOD_SPEC = {'a': -True}\n",
            }
            for name, code in bad_ast_cases.items():
                with self.subTest(bad_ast=name):
                    p = td_path / f"{name}.py"
                    p.write_text(code, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        thin_compiler.extract_method_spec(p)

            # 1b) Codex B2: summary_projection forbids cross-op target key collisions while allowing same-source -> distinct targets!
            meter_m = json.loads((METER_GOLDEN / "methods" / "meter-telemetry-ingest.json").read_text(encoding="utf-8"))["manifest"]
            dup_copy_static = json.loads(json.dumps(meter_m))
            dup_copy_static["applicable_domain"]["gx.method_contract/1"] = {
                "summary_projection": {
                    "copy_keys": ["status"],
                    "static_fields": {"status": "OK"},
                }
            }
            probs_cs = capability_contract.method_contract_problems(dup_copy_static)
            self.assertTrue(any("duplicate target key 'status'" in p and "copy_keys" in p and "static_fields" in p for p in probs_cs), probs_cs)

            dup_pluck_first = json.loads(json.dumps(meter_m))
            dup_pluck_first["applicable_domain"]["gx.method_contract/1"] = {
                "summary_projection": {
                    "pluck_lists": {"id_out": {"source": "items", "field": "id"}},
                    "first_item_fields": {"id_out": {"source": "items", "field": "id"}},
                }
            }
            probs_pf = capability_contract.method_contract_problems(dup_pluck_first)
            self.assertTrue(any("duplicate target key 'id_out'" in p and "pluck_lists" in p and "first_item_fields" in p for p in probs_pf), probs_pf)

            ok_same_src_diff_dst = json.loads(json.dumps(meter_m))
            ok_same_src_diff_dst["applicable_domain"]["gx.method_contract/1"] = {
                "summary_projection": {
                    "copy_keys": ["status"],
                    "pluck_lists": {"all_ids": {"source": "items", "field": "id"}},
                    "first_item_fields": {"first_id": {"source": "items", "field": "id"}},
                    "static_fields": {"read_with": "gx_read_artifact"},
                }
            }
            self.assertEqual(capability_contract.method_contract_problems(ok_same_src_diff_dst), [])

            # 1c) Codex B4: compiler refuses non-empty / existing-file / source-ancestor out_dir without deleting a single byte!
            iso_src_dir = td_path / "author_workspace"
            iso_src_dir.mkdir()
            src_copy = iso_src_dir / "sensor_drift_calibration.py"
            src_copy.write_bytes(SENSOR_SCRIPT.read_bytes())
            sibling_file = iso_src_dir / "unrelated_notes.txt"
            sibling_file.write_bytes(b"KEEP_ME_INTACT\n")
            for bad_out, exc_cls in (
                (iso_src_dir, ValueError),           # source parent dir
                (td_path, ValueError),               # source ancestor dir
                (src_copy, ValueError),              # source file itself
                (sibling_file, FileExistsError),     # existing file
            ):
                with self.subTest(protected_out=str(bad_out)):
                    with self.assertRaises(exc_cls):
                        thin_compiler.compile_package(src_copy, bad_out)
            non_empty_out = td_path / "non_empty_out"
            non_empty_out.mkdir()
            (non_empty_out / "keep.txt").write_bytes(b"STILL_HERE\n")
            with self.assertRaises(FileExistsError):
                thin_compiler.compile_package(src_copy, non_empty_out)
            self.assertEqual(src_copy.read_bytes(), SENSOR_SCRIPT.read_bytes())
            self.assertEqual(sibling_file.read_bytes(), b"KEEP_ME_INTACT\n")
            self.assertEqual((non_empty_out / "keep.txt").read_bytes(), b"STILL_HERE\n")
            # Empty existing dir IS permitted
            empty_out = td_path / "empty_existing_out"
            empty_out.mkdir()
            res_empty = thin_compiler.compile_package(src_copy, empty_out)
            self.assertEqual(res_empty["id"], "org.gx.sensor-drift-calibration")

            # 2) Compile-time parameter_specs strict type whitelist (Claude R04 §6 #4: reject bool/boolean/flaot)
            base_sensor = SENSOR_SCRIPT.read_text(encoding="utf-8")
            bad_spec_patches = [
                ("boolean_type", '"type": "float"', '"type": "boolean"'),
                ("bool_type", '"type": "float"', '"type": "bool"'),
                ("typo_flaot", '"type": "float"', '"type": "flaot"'),
                ("min_gt_max", '"min": -50.0,\n                "max": 50.0', '"min": 60.0,\n                "max": 50.0'),
                ("default_in_specs", '"description": "Rolling window size for drift smoothing."', '"default": 3'),
                ("invalid_default_out_of_range", '"window_size": 3,', '"window_size": 999,'),
                ("non_string_version", '"capability_version": "1",', '"capability_version": 1,'),
            ]
            for label, old, new in bad_spec_patches:
                with self.subTest(bad_compile=label):
                    self.assertIn(old, base_sensor)
                    bad_p = td_path / f"bad_{label}.py"
                    bad_p.write_text(base_sensor.replace(old, new, 1), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        thin_compiler.compile_package(bad_p, td_path / f"out_{label}")

            # 3) Dual `project()` + `summary_projection` rejected at BOTH compile time AND catalog_invariants!
            hooks_py = td_path / "bad_hooks.py"
            hooks_py.write_text(
                "def project(content):\n    return content\n"
                "def register(ctx):\n    ctx.capabilities.add_manifest('methods/sensor-drift-calibration.json')\n"
                "    ctx.goal_methods.register('sensor-drift-calibration@1', project=project)\n",
                encoding="utf-8",
            )
            multi_conflict = td_path / "multi_conflict.py"
            (td_path / "algo.py").write_bytes(SENSOR_SCRIPT.read_bytes())
            multi_conflict.write_text(
                "GX_METHOD_SPEC = {\n"
                "  'package': {'id': 'org.gx.bad-dual', 'version': '1.0.0', 'description': 'bad', 'plugin_py': 'bad_hooks.py'},\n"
                "  'methods': [{\n"
                "    'capability_id': 'sensor-drift-calibration', 'version': '1', 'script': 'algo.py',\n"
                "    'args': ['{in.raw_readings}', '{out.dir}'],\n"
                "    'outputs': [{'name': 'out.json', 'kind': 'file:json_report', 'required': True, 'nature': 'analysis', 'source_roles': ['raw_readings']}],\n"
                "    'method_card': {'family': 'f', 'mechanism': 'm', 'objective': 'o', 'estimator': 'e', 'training_data_lineage': 'n'},\n"
                "    'contract': {'summary_projection': {'copy_keys': ['a']}},\n"
                "    'limitations': 'none',\n"
                "  }],\n"
                "}\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx_err:
                thin_compiler.compile_package(multi_conflict, td_path / "out_conflict")
            self.assertIn("project()", str(ctx_err.exception))

            # Mixed-migration package: Method A keeps project() while Method B uses summary_projection (per-capability check allows!)
            mixed_hooks = td_path / "mixed_hooks.py"
            mixed_hooks.write_text(
                "def project(content):\n    return content\n"
                "def register(ctx):\n"
                "    ctx.capabilities.add_manifest('methods/method-a.json')\n"
                "    ctx.capabilities.add_manifest('methods/method-b.json')\n"
                "    ctx.goal_methods.register('method-a@1', project=project)\n",
                encoding="utf-8",
            )
            mixed_spec = td_path / "mixed_spec.py"
            mixed_spec.write_text(
                "GX_METHOD_SPEC = {\n"
                "  'package': {'id': 'org.gx.mixed-mig', 'version': '1.0.0', 'description': 'mixed', 'plugin_py': 'mixed_hooks.py'},\n"
                "  'methods': [\n"
                "    {'capability_id': 'method-a', 'version': '1', 'script': 'algo.py', 'args': ['{in.raw_readings}', '{out.dir}'],\n"
                "     'outputs': [{'name': 'out.json', 'kind': 'file:json_report', 'required': True, 'nature': 'analysis', 'source_roles': ['raw_readings']}],\n"
                "     'method_card': {'family': 'f', 'mechanism': 'm', 'objective': 'o', 'estimator': 'e', 'training_data_lineage': 'n'},\n"
                "     'limitations': 'none'},\n"
                "    {'capability_id': 'method-b', 'version': '1', 'script': 'algo.py', 'args': ['{in.raw_readings}', '{out.dir}'],\n"
                "     'outputs': [{'name': 'out.json', 'kind': 'file:json_report', 'required': True, 'nature': 'analysis', 'source_roles': ['raw_readings']}],\n"
                "     'method_card': {'family': 'f', 'mechanism': 'm', 'objective': 'o', 'estimator': 'e', 'training_data_lineage': 'n'},\n"
                "     'contract': {'summary_projection': {'copy_keys': ['a']}},\n"
                "     'limitations': 'none'},\n"
                "  ],\n"
                "}\n",
                encoding="utf-8",
            )
            mixed_res = thin_compiler.compile_package(mixed_spec, td_path / "out_mixed")
            self.assertEqual(mixed_res["capabilities"], ["method-a@1", "method-b@1"])

            # Also verify `catalog_invariants.package_taxonomy_problems` catches dual project() + summary_projection
            fake_loaded = SimpleNamespace(
                pin=SimpleNamespace(id="org.gx.bad-dual", version="1.0.0"),
                manifest=SimpleNamespace(kind="tool_provider"),
                contributions=SimpleNamespace(
                    tools={},
                    goal_tools={},
                    research_modules={},
                    verifiers={},
                    workflows=(),
                    capabilities=("methods/foo.json",),
                    goal_methods={"foo@1": SimpleNamespace(project=lambda x: x)},
                ),
                read_file=lambda rel: json.dumps({
                    "manifest": {
                        "capability_id": "foo",
                        "version": "1",
                        "applicable_domain": {"gx.method_contract/1": {"summary_projection": {"copy_keys": ["a"]}}},
                    }
                }).encode("utf-8") if rel == "methods/foo.json" else (_ for _ in ()).throw(KeyError(rel)),
            )
            inv_probs = catalog_invariants.package_taxonomy_problems(fake_loaded)
            self.assertTrue(any("summary_projection" in p and "project()" in p for p in inv_probs), inv_probs)

            # 4) Verify `loader.py` has ZERO imports of `thin_compiler` / `gx_plugin_build`!
            loader_src = (GX_H / "gx_core" / "plugins" / "loader.py").read_text(encoding="utf-8")
            self.assertNotIn("thin_compiler", loader_src)
            self.assertNotIn("gx_plugin_build", loader_src)

    def test_02_benchmark1a_golden_meter_equivalence_and_cross_env_repro(self):
        """Benchmark 1a: `org.gx.meter-energy-audit` 1A compile == hand-written golden `digest_files`, cross-cwd/HOME reproducible, workflow passes."""
        gold_files = plugin_catalog.read_package(METER_GOLDEN)
        gold_sha = plugin_catalog.digest_files(gold_files)
        installed_meter = GX_H / "plugins" / "installed" / "org.gx.meter-energy-audit" / "1.0.0"

        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            out1, out2 = Path(d1) / "meter_a", Path(d2) / "meter_b"
            home1, home2 = Path(d1) / "h1", Path(d2) / "h2"
            cwd1, cwd2 = Path(d1) / "c1", Path(d2) / "c2"
            for p in (home1, home2, cwd1, cwd2):
                p.mkdir(parents=True, exist_ok=True)

            env1 = {**os.environ, "HOME": str(home1), "PYTHONPATH": f"{GX_H}:{ROOT}", "PYTHONDONTWRITEBYTECODE": "1", "GX_CODEX_OFFLINE": "1"}
            env2 = {**os.environ, "HOME": str(home2), "PYTHONPATH": f"{GX_H}:{ROOT}", "PYTHONDONTWRITEBYTECODE": "1", "GX_CODEX_OFFLINE": "1"}

            r1 = subprocess.run([sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "compile", str(METER_SPEC), "--out", str(out1)], cwd=str(cwd1), env=env1, text=True, capture_output=True, timeout=30)
            r2 = subprocess.run([sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "compile", str(METER_SPEC), "--out", str(out2)], cwd=str(cwd2), env=env2, text=True, capture_output=True, timeout=30)
            self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
            self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)

            f1 = plugin_catalog.read_package(out1)
            f2 = plugin_catalog.read_package(out2)
            self.assertEqual(plugin_catalog.digest_files(f1), plugin_catalog.digest_files(f2))
            self.assertEqual(plugin_catalog.digest_files(f1), gold_sha)
            self.assertNotIn("spec_meter_energy_audit.py", f1)
            self.assertEqual(set(f1), set(gold_files))

            # Semantic & portable_digest equivalence vs live installed `org.gx.meter-energy-audit/1.0.0`
            for mrel in ("methods/meter-telemetry-ingest.json", "methods/meter-energy-balance.json"):
                self.assertEqual(
                    json.loads(f1[mrel].decode("utf-8")),
                    json.loads((installed_meter / mrel).read_text(encoding="utf-8")),
                )
            for srel in ("scripts/ingest_telemetry.py", "scripts/evaluate_balance.py", "plugin.py"):
                self.assertEqual(f1[srel], (installed_meter / srel).read_bytes())

            # Run real 2-step meter workflow on compiled package in isolated station
            iso_home, iso_inst, iso_wp = _build_isolated_station(Path(d1) / "iso_meter", [(out1, gold_sha)])
            reg = plugin_loader.bootstrap(iso_inst, iso_wp, selected=[("org.gx.meter-energy-audit", "1.0.0")])
            self.assertEqual(reg.failures, {})
            pkg = reg.get("org.gx.meter-energy-audit", "1.0.0")
            self.assertEqual(pkg.pin.digest, gold_sha)
            for mrel in ("methods/meter-telemetry-ingest.json", "methods/meter-energy-balance.json"):
                b_compiled = shipped._package_bundle(pkg, mrel)
                installed_reg = plugin_loader.bootstrap(selected=[("org.gx.meter-energy-audit", "1.0.0")])
                b_inst = shipped._package_bundle(installed_reg.get("org.gx.meter-energy-audit", "1.0.0"), mrel)
                self.assertEqual(shipped.portable_digest(b_compiled), shipped.portable_digest(b_inst))

    def test_03_parameter_specs_funnel_preflight_adapter_and_public_details(self):
        """Fail-closed launch_plan funnel (exact 5 callers, only review+ladder exempt), byte-identical preflight, adapter effective params, public detail hash stability."""
        # 1) Verifiable grep/AST enumeration of ALL direct `launch_plan(` call sites in gx_core/
        call_sites: list[tuple[str, int, bool]] = []
        for py in sorted((GX_H / "gx_core").rglob("*.py")):
            rel = str(py.relative_to(GX_H / "gx_core"))
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    is_lp = (isinstance(fn, ast.Attribute) and fn.attr == "launch_plan") or (
                        isinstance(fn, ast.Name) and fn.id == "launch_plan"
                    )
                    if is_lp:
                        exempt = any(
                            kw.arg == "validate_parameter_specs"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value is False
                            for kw in node.keywords
                        )
                        call_sites.append((rel, node.lineno, exempt))
        files_only = sorted((rel, exempt) for rel, _, exempt in call_sites)
        self.assertEqual(len(call_sites), 5, f"Unexpected launch_plan call sites: {call_sites}")
        exempt_files = sorted(rel for rel, _, ex in call_sites if ex)
        self.assertEqual(exempt_files, ["capabilities/ladder.py", "capabilities/review.py"])
        enforced_files = sorted(rel for rel, _, ex in call_sites if not ex)
        self.assertEqual(enforced_files, ["jobs/applicability.py", "jobs/service.py", "jobs/service.py"])

        # 2) Compile sensor-drift plugin and test fail-closed launch_plan vs early preflight byte-identical messages
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pkg_dir = td_path / "sensor_pkg"
            res_c = thin_compiler.compile_package(SENSOR_SCRIPT, pkg_dir)
            m_doc = json.loads((pkg_dir / "methods" / "sensor-drift-calibration.json").read_text(encoding="utf-8"))
            m_manifest = m_doc["manifest"]
            bundle = {
                "manifest": m_manifest,
                "entry_script": {
                    "path": f"plugins/installed/org.gx.sensor-drift-calibration/1.0.0/scripts/sensor_drift_calibration.py",
                    "sha256": m_manifest["source"]["sha256"],
                },
            }
            env_v = cap_manifest.EnvView(env_id="control-plane-python", python=sys.executable, binaries={}, prefix=None)

            # Valid with default-free negative -1.2 (defaults fill window_size=3, mode="linear")
            with mock.patch.object(cap_manifest, "script_path", return_value=pkg_dir / "scripts" / "sensor_drift_calibration.py"):
                plan = cap_manifest.launch_plan(
                    bundle, env_v,
                    inputs={"raw_readings": str(SENSOR_DIR / "raw_readings_pos.json")},
                    out_dir=str(td_path / "out"),
                    parameters={"baseline_offset": -1.2},
                )
                self.assertIn("--baseline-offset=-1.2", plan.argv)
                self.assertIn("3", plan.argv)
                self.assertIn("linear", plan.argv)

                # Explicit validate_parameter_specs=False allows review placeholders & probe without params!
                plan_rev = cap_manifest.launch_plan(
                    bundle, env_v,
                    inputs={"raw_readings": "<in.raw_readings>"},
                    out_dir="<out.dir>",
                    parameters={"baseline_offset": "<param.baseline_offset>", "window_size": "<param.window_size>", "mode": "<param.mode>"},
                    validate_parameter_specs=False,
                )
                self.assertIn("--baseline-offset=<param.baseline_offset>", plan_rev.argv)
                plan_probe = cap_manifest.launch_plan(
                    bundle, env_v,
                    argv_template=["{env.python}", "-I", "-B", "{entry_script}", "--help"],
                    out_dir=str(td_path / "probe"),
                    validate_parameter_specs=False,
                )
                self.assertIn("--help", plan_probe.argv)

                # Byte-identical refusal reasons between `launch_plan` and `validate_declared_parameters`!
                bad_param_cases = [
                    ("missing_required", {}),
                    ("bool_as_int", {"baseline_offset": -1.2, "window_size": True}),
                    ("float_as_int", {"baseline_offset": -1.2, "window_size": 3.5}),
                    ("nan_float", {"baseline_offset": float("nan")}),
                    ("inf_float", {"baseline_offset": float("inf")}),
                    ("below_min", {"baseline_offset": -50.1}),
                    ("above_max", {"baseline_offset": -1.2, "window_size": 33}),
                    ("bad_choice", {"baseline_offset": -1.2, "mode": "quadratic"}),
                    ("undeclared", {"baseline_offset": -1.2, "extra_bogus": 1}),
                ]
                for cname, bad_p in bad_param_cases:
                    with self.subTest(bad_param=cname):
                        with self.assertRaises(SchemaInvalid) as e_lp:
                            cap_manifest.launch_plan(
                                bundle, env_v,
                                inputs={"raw_readings": str(SENSOR_DIR / "raw_readings_pos.json")},
                                out_dir=str(td_path / "out"),
                                parameters=bad_p,
                            )
                        with self.assertRaises(SchemaInvalid) as e_pre:
                            eff = cap_manifest.effective_parameters(m_manifest, bad_p)
                            capability_contract.validate_declared_parameters(m_manifest, eff)
                        self.assertEqual(e_lp.exception.message, e_pre.exception.message)

                # Pending dynamic parameter skip (for recipes)
                capability_contract.validate_declared_parameters(
                    m_manifest,
                    cap_manifest.effective_parameters(m_manifest, {"baseline_offset": "{dynamic_offset}"}),
                    allow_pending_keys=frozenset({"baseline_offset"}),
                )

            # 3) Effective parameters passed to adapter `validate_inputs` in BOTH jobs/service.py AND jobs/applicability.py!
            iso_home, iso_inst, iso_wp = _build_isolated_station(td_path / "iso_adapt", [(pkg_dir, res_c["sha256"])])
            captured_adapter_params: list[tuple[str, dict]] = []

            def _fake_adapter_call(parser, fn, args, **kw):
                if fn == "validate_inputs":
                    captured_adapter_params.append((fn, dict(args[1])))
                return job_adapter.AdapterAnswer(ok=True, result=[])

            # Test applicability.py directly with a bundle that has a fake parser + defaults omitted by caller!
            db_path = td_path / "adapt.db"
            conn = store.open_store(db_path)
            try:
                from gx_core.p0 import schema as p0_schema
                p0_schema.install(conn)
                arts = ArtifactService(conn)
                with store.transaction(conn):
                    rid = records.create_run(conn, objective="adapter check", project_ref="p", actor="t", budget_ref="b", inputs={})
                a_raw = arts.publish_bytes(namespace=rid, rel_path="raw.json", run_id=rid, kind="job_input", data=(SENSOR_DIR / "raw_readings_pos.json").read_bytes())
                im = arts.make_input_manifest(namespace=rid, rel_path="im.json", run_id=rid, entries=[{"role": "raw_readings", "artifact_ref": a_raw.artifact_ref}])
                fake_cap = {
                    "capability_version": "sensor-drift-calibration@1",
                    "env_id": "control-plane-python",
                    "manifest": m_manifest,
                    "bundle": {**bundle, "parser": {"path": "adapters/local/fake.py", "sha256": "0" * 64}},
                }
                fake_env = {"env_id": "control-plane-python", "status": "READY", "python_executable": sys.executable, "binary_paths": {}, "prefix": ""}
                with (
                    mock.patch.object(cap_manifest, "script_path", return_value=pkg_dir / "scripts" / "sensor_drift_calibration.py"),
                    mock.patch.object(job_adapter, "call", side_effect=_fake_adapter_call),
                ):
                    found, _ = job_applicability._content(fake_cap, arts, im.artifact_ref, {"baseline_offset": -1.2}, fake_env)
                self.assertEqual(found["parameters"], [])
                self.assertEqual(len(captured_adapter_params), 1)
                self.assertEqual(captured_adapter_params[0][1], {"baseline_offset": -1.2, "window_size": 3, "mode": "linear"})

                # Also verify `jobs/service.py:605` passes effective parameters (with defaults filled) to adapter `validate_inputs`
                # while keeping raw `request["parameters"]` intact in idempotency/submit_intent!
                captured_svc_params: list[dict] = []
                def _fake_svc_adapter(parser, fn, args, **kw):
                    if fn == "validate_inputs":
                        captured_svc_params.append(dict(args[1]))
                    return job_adapter.AdapterAnswer(ok=True, result=[])
                svc = job_service.JobService(conn)
                fake_cap_svc = {**fake_cap, "capability_id": "sensor-drift-calibration", "version": "1", "manifest_sha256": cap_manifest.content_sha256(bundle)}
                with (
                    mock.patch.object(cap_manifest, "script_path", return_value=pkg_dir / "scripts" / "sensor_drift_calibration.py"),
                    mock.patch.object(job_adapter, "call", side_effect=_fake_svc_adapter),
                    mock.patch.object(svc, "_admission_prerequisites", return_value=(fake_cap_svc, m_manifest, fake_env, env_v, None, None)),
                    mock.patch.object(svc, "_budget_amounts", side_effect=RuntimeError("STOP_AFTER_ADAPTER")),
                ):
                    with self.assertRaisesRegex(RuntimeError, "STOP_AFTER_ADAPTER"):
                        svc.submit(
                            run_id=rid,
                            capability_version="sensor-drift-calibration@1",
                            input_manifest_ref=im.artifact_ref,
                            parameters={"baseline_offset": -1.2},
                            idempotency_key="idem_svc_eff",
                        )
                self.assertEqual(captured_svc_params, [{"baseline_offset": -1.2, "window_size": 3, "mode": "linear"}])
            finally:
                conn.close()

            # 4) Public detail signature projection & `_public_card` publish/re-read hash stability!
            card_pre = v62_catalog.card_from_bundle(bundle, shipped.portable_digest(bundle), metric_contract=True)
            self.assertIn("parameter_specs", card_pre)
            self.assertEqual(card_pre["parameter_specs"]["baseline_offset"]["required"], True)
            self.assertEqual(card_pre["parameter_specs"]["baseline_offset"]["type"], "float")
            self.assertEqual(card_pre["parameter_specs"]["baseline_offset"]["min"], -50.0)
            self.assertEqual(card_pre["parameter_specs"]["window_size"]["required"], False)
            self.assertEqual(card_pre["parameter_specs"]["window_size"]["default"], 3)
            self.assertEqual(card_pre["parameter_specs"]["mode"]["choices"], ["linear", "offset_only"])
            # Re-projection through `_public_card` (exact path of v62_native.py:655 & v62_catalog.py:465) MUST preserve exact SHA-256!
            card_reread = v62_catalog._public_card(card_pre, metric_contract=True)
            self.assertEqual(ids.sha256_of_obj(card_pre), ids.sha256_of_obj(card_reread))
            self.assertEqual(card_reread["parameter_specs"], card_pre["parameter_specs"])
            # Internal `gx.method_contract/1` MUST stay stripped from public card!
            self.assertNotIn("gx.method_contract/1", card_pre.get("applicable_domain") or {})

    def test_04_benchmark1b_second_author_sensor_drift_admit_lead_5state_and_sentinel(self):
        """Benchmark 1b: 2nd author plugin with zero-exec sentinel, real `admit(install=False)`, Lead 5-state + `-1.2` + `summary_projection` + inverse control."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pkg_dir = td_path / "sensor_pkg"
            sentinel_file = td_path / "sentinel_fired.txt"

            # 1) Compile + digest + inspect + index + cold query + verify + verify-catalog with file-writing sentinel armed!
            env_sent = {
                **os.environ,
                "GX_2C1_SENTINEL_FILE": str(sentinel_file),
                "GX_CODEX_OFFLINE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": f"{GX_H}:{ROOT}",
            }
            comp_proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "compile", str(SENSOR_SCRIPT), "--out", str(pkg_dir)],
                env=env_sent, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(comp_proc.returncode, 0, comp_proc.stderr + comp_proc.stdout)
            comp_info = json.loads(comp_proc.stdout)
            pkg_sha = comp_info["sha256"]
            # Original script bytes copied untouched!
            self.assertEqual((pkg_dir / "scripts" / "sensor_drift_calibration.py").read_bytes(), SENSOR_SCRIPT.read_bytes())
            self.assertFalse(sentinel_file.exists(), "Sentinel fired during plugin compile!")

            # CLI `plugin digest` with sentinel armed
            dig_proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "digest", str(pkg_dir)],
                env=env_sent, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(dig_proc.returncode, 0, dig_proc.stderr + dig_proc.stdout)
            self.assertEqual(json.loads(dig_proc.stdout)["sha256"], pkg_sha)
            self.assertFalse(sentinel_file.exists(), "Sentinel fired during plugin digest!")

            # AST audit: 1A compiler must contain ZERO dynamic-import/exec/subprocess primitives!
            compiler_src = (GX_H / "gx_libs" / "gx_plugin_build" / "thin_compiler.py").read_text(encoding="utf-8")
            for forbidden in ("import_module", "spec_from_file_location", "runpy", "subprocess", "eval(", "exec("):
                self.assertNotIn(forbidden, compiler_src)

            # Install into isolated temp station, build static index, cold query, verify, verify-catalog — sentinel MUST stay uncreated!
            iso_home, iso_inst, iso_wp = _build_isolated_station(td_path / "iso_station", [(pkg_dir, pkg_sha)])
            probe_zero_exec = f"""
import os
from pathlib import Path
from gx_core import config
from gx_core.plugins import catalog as plugin_catalog, catalog_invariants, loader, static_catalog_index
from gx_core.p0 import catalog_index

import gx_core
config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_home)!r}).resolve()), gx_core.__file__
if hasattr(catalog_index, '_clear_cache'):
    catalog_index._clear_cache()

# Build static catalog index in isolated station
idx_doc = static_catalog_index.build_index(
    harness_root=config.HARNESS_ROOT,
    config_dir=config.CONFIG_DIR,
    install_root=Path({str(iso_inst)!r}),
)
assert any(m.get("capability_version") == "sensor-drift-calibration@1" for m in idx_doc["active_methods"])
# Cold catalog_index lookup
methods = catalog_index.installed_methods()
hit = [m for m in methods if m.get("capability_version") == "sensor-drift-calibration@1"]
assert len(hit) == 1 and "parameter_specs" in hit[0], hit
# Catalog verify (digest verification without loading script)
cat = plugin_catalog.Catalog.current()
verified_pkg = cat.verified(("org.gx.sensor-drift-calibration", "1.0.0"))
assert verified_pkg.pin.digest == {pkg_sha!r}
# Plugin verify-catalog invariants
rep = catalog_invariants.release_catalog_report(config_dir=config.CONFIG_DIR, install_root=Path({str(iso_inst)!r}))
assert rep["ok"], rep["problems"]
print("ZERO_EXEC_PIPELINE_OK")
"""
            env_sent_iso = {**env_sent, "PYTHONPATH": f"{iso_home}:{ROOT}"}
            p_zero = subprocess.run([sys.executable, "-B", "-c", probe_zero_exec], cwd=str(td_path), env=env_sent_iso, text=True, capture_output=True, timeout=60)
            self.assertEqual(p_zero.returncode, 0, p_zero.stderr + p_zero.stdout)
            self.assertIn("ZERO_EXEC_PIPELINE_OK", p_zero.stdout)
            self.assertFalse(sentinel_file.exists(), "Sentinel fired during index/query/verify-catalog!")

            # 2) Real `plugins.admission.admit(..., install=False)` verifying BOTH outputs positive/negative + real nonzero_exit stderr!
            admit_res = admission.admit(
                pkg_dir, pkg_sha, SENSOR_CONTROLS,
                GX_H / "plugins" / "installed",
                GX_H / "config" / "workflow_packages.json",
                install=False,
            )
            self.assertTrue(admit_res["passed"], json.dumps(admit_res, indent=2))
            self.assertEqual(len(admit_res["cases"]), 5)
            err_case = next(c for c in admit_res["cases"] if c["id"] == "err_malformed_readings_nonzero_exit")
            self.assertEqual(err_case["job_status"], "FAILED")
            self.assertEqual(err_case["exit_code"], 2)
            self.assertIn("MALFORMED_SENSOR_READINGS", err_case["terminal_diagnostic"])
            self.assertNotIn("installed", admit_res)

            # 3) Illegal parameter in `admit` fails PRE-EXECUTION (not nonzero_exit, 0 compute!)
            bad_ctrl = td_path / "bad_param_controls.json"
            bad_ctrl_doc = json.loads(SENSOR_CONTROLS.read_text(encoding="utf-8"))
            bad_ctrl_doc["cases"] = [
                bad_ctrl_doc["cases"][0],
                bad_ctrl_doc["cases"][1],
                {
                    "id": "bad_param_out_of_range",
                    "control": "error",
                    "inputs": {"raw_readings": str(SENSOR_DIR / "raw_readings_pos.json")},
                    "parameters": {"baseline_offset": 999.0, "window_size": 3, "mode": "linear"},
                    "expected_error": {"stderr_contains": "should_never_run_script"},
                },
            ]
            # Copy referenced input files next to bad_ctrl
            for fn in ("cal_table.json", "raw_readings_pos.json", "raw_readings_neg.json"):
                shutil.copy2(SENSOR_DIR / fn, td_path / fn)
            bad_ctrl.write_text(json.dumps(bad_ctrl_doc), encoding="utf-8")
            bad_admit = admission.admit(
                pkg_dir, pkg_sha, bad_ctrl,
                GX_H / "plugins" / "installed",
                GX_H / "config" / "workflow_packages.json",
                install=False,
            )
            self.assertFalse(bad_admit["passed"])
            bad_row = next(c for c in bad_admit["cases"] if c["id"] == "bad_param_out_of_range")
            self.assertNotIn("job_id", bad_row)  # Refused pre-submission (0 compute spent!)
            self.assertIn("must be <= 50.0", bad_row["failure"])

            # 4) Isolated Lead `gx_decide_revision` 5-state + public detail before/after auth + summary_projection + inverse-order control!
            # Build inverse-order variant where `calibrated-readings.json` is FIRST and `drift-diagnostics.json` is SECOND
            inv_script = td_path / "sensor_drift_inverse.py"
            orig_src = SENSOR_SCRIPT.read_text(encoding="utf-8")
            out_a = orig_src.index('"name": "drift-diagnostics.json"')
            out_b = orig_src.index('"name": "calibrated-readings.json"')
            self.assertLess(out_a, out_b)
            # Swap output order cleanly by replacing the two-element outputs list
            old_outputs = '''    "outputs": [
        {
            "name": "drift-diagnostics.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
        {
            "name": "calibrated-readings.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
    ],'''
            new_outputs = '''    "outputs": [
        {
            "name": "calibrated-readings.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
        {
            "name": "drift-diagnostics.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
    ],'''
            self.assertIn(old_outputs, orig_src)
            inv_src = (
                orig_src
                .replace('"id": "org.gx.sensor-drift-calibration"', '"id": "org.gx.sensor-drift-inverse"')
                .replace('"capability_id": "sensor-drift-calibration"', '"capability_id": "sensor-drift-inverse"')
                .replace(old_outputs, new_outputs, 1)
            )
            inv_script.write_text(inv_src, encoding="utf-8")
            inv_pkg_dir = td_path / "sensor_inv_pkg"
            inv_info = thin_compiler.compile_package(inv_script, inv_pkg_dir)

            # Build deterministic variant for Codex B1 real `calibration_scope` reuse (`referenced`) vs 3.0 / True refusal parity
            det_script = td_path / "sensor_drift_det.py"
            det_src = (
                orig_src
                .replace('"id": "org.gx.sensor-drift-calibration"', '"id": "org.gx.sensor-drift-det"')
                .replace('"capability_id": "sensor-drift-calibration"', '"capability_id": "sensor-drift-det"')
                .replace(
                    '"training_data_lineage": "none (deterministic analytical calibration)",',
                    '"training_data_lineage": "none (deterministic analytical calibration)",\n'
                    '        "applicable_domain": {"randomness": {"mode": "deterministic"}},',
                    1,
                )
            )
            self.assertIn('"randomness": {"mode": "deterministic"}', det_src)
            det_script.write_text(det_src, encoding="utf-8")
            det_pkg_dir = td_path / "sensor_det_pkg"
            det_info = thin_compiler.compile_package(det_script, det_pkg_dir)

            lead_home, lead_inst, lead_wp = _build_isolated_station(
                td_path / "iso_lead",
                [(pkg_dir, pkg_sha), (inv_pkg_dir, inv_info["sha256"]), (det_pkg_dir, det_info["sha256"])],
            )
            lead_env = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{lead_home}:{ROOT}"}
            lead_direct = f"""
import json
from pathlib import Path
from gx_core import config
from gx_core.errors import SchemaInvalid
from gx_core.native_release import native_state
from gx_core.p0 import capability_summary, capability_views, cli, harness_policy, v62_native, v6_goal, v6_jobs, v6_native
from gx_core.persistence import store
from acceptance.v622.test_close import SurveyedStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch_op

import gx_core
config.HARNESS_ROOT = Path({str(lead_home)!r})
config.CONFIG_DIR = Path({str(lead_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(lead_home)!r}).resolve()), gx_core.__file__
assert config.HARNESS_ROOT.resolve() == Path({str(lead_home)!r}).resolve()

class _IsoStudy(SurveyedStudy):
    def _start_goal(self):
        budget = {{"job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200, "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}}
        spec = {{
            "project": "gx-research",
            "mode": "goal",
            "objective": "Calibrate sensor drift diagnostics and series.",
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "research_effort": "medium",
            "run_budget": budget,
            "workspace_budget": budget,
            "turn_token_budget": 1000,
            "capabilities": ["sensor-drift-calibration@1", "sensor-drift-inverse@1", "sensor-drift-det@1"],
            "input_files": [
                {{"path": {str(SENSOR_DIR / 'cal_table.json')!r}, "role": "calibration_table"}},
                {{"path": {str(SENSOR_DIR / 'raw_readings_pos.json')!r}, "role": "raw_readings"}},
            ],
        }}
        self.state.mkdir(parents=True, exist_ok=True)
        with native_state(self.state):
            conn = store.open_store(self.state / "gx.db")
            try:
                cli.start(conn, self.state, spec, run_key="bench1b-lead")
            finally:
                conn.close()

work = Path({str(td_path / 'lead_run')!r})
with _IsoStudy(work) as s:
    # A) First screen has NO parameter_specs; Lead & Module detail query BOTH have identical parameter_specs & stable source_ref!
    lead = s.lead
    lead_cs = s.brief(lead).get("capability_summary") or {{}}
    assert "parameter_specs" not in json.dumps(lead_cs)
    det = s.call(lead, v62_native.QUERY, {{"kind": "method", "reference": "sensor-drift-calibration@1"}}, "q-det-lead")
    assert det["spec"]["parameter_specs"]["baseline_offset"]["required"] is True
    assert det["spec"]["parameter_specs"]["window_size"]["default"] == 3
    assert "source_ref" in det

    # State 1: Optional calibration_table omitted + negative -1.2
    d1 = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Run without optional calibration_table using negative -1.2",
        "evidence_refs": [s.materials[1]],
        "ops": [
            {{**make_branch_op("b1"), "budget_limits": {{"job_submissions": 6, "cpu_seconds": 300}}}},
            {{
                "op": "add_node", "branch": "local:b1", "node": "local:n1",
                "capability": "sensor-drift-calibration@1",
                "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
                "parameters": {{"baseline_offset": -1.2}},
                "question": "Drift without calibration table",
            }},
        ],
    }}}}, "dec-s1")
    n1 = s.settle(d1["aliases"]["local:n1"])
    assert n1["status"] == "SUCCEEDED", n1
    s.advance()
    lead = s.next_actor("run")

    # State 2: Optional calibration_table BEFORE required raw_readings -> both outputs coexist!
    d2 = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Run with calibration_table before raw_readings",
        "evidence_refs": [s.materials[0], s.materials[1]],
        "ops": [{{
            "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n2",
            "capability": "sensor-drift-calibration@1",
            "inputs": [
                {{"role": "calibration_table", "ref": s.materials[0]}},
                {{"role": "raw_readings", "ref": s.materials[1]}},
            ],
            "parameters": {{"baseline_offset": -1.2, "window_size": 3, "mode": "linear"}},
            "question": "Drift with calibration table",
        }}],
    }}}}, "dec-s2")
    n2 = s.settle(d2["aliases"]["local:n2"])
    assert n2["status"] == "SUCCEEDED", n2
    from gx_core.p0 import v62_outputs
    rec_n2 = v62_outputs.recorded_outputs(s.conn, s.run_id, n2["job_id"])
    assert rec_n2 is not None, "Missing sealed execution receipt for n2"
    sci_n2, _logs_n2 = rec_n2
    out_names = {{o["output_name"] for o in sci_n2}}
    assert {{"drift-diagnostics.json", "calibrated-readings.json"}} <= out_names, (out_names, sci_n2)
    s.advance()
    lead = s.next_actor("run")
    brief_n2 = s.brief(lead)
    obs_n2 = next(o.get("observation") for o in brief_n2.get("observations") or () if o.get("node_id") == d2["aliases"]["local:n2"])
    assert obs_n2["schema"] == "gx.sensor_drift_diagnostics/1", obs_n2
    assert obs_n2["read_full_diagnostics_with"] == "gx_read_artifact", obs_n2
    assert obs_n2["channel_ids"] == ["ch_main", "ch_aux"], obs_n2
    assert obs_n2["primary_channel"] == "ch_main", obs_n2
    assert "verbose_audit_trace" not in obs_n2

    # Inverse-order negative control: calibrated-readings.json FIRST -> summary_projection does NOT match -> raw pass-through!
    d_inv = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Inverse output order control",
        "evidence_refs": [s.materials[1]],
        "ops": [{{
            "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n_inv",
            "capability": "sensor-drift-inverse@1",
            "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
            "parameters": {{"baseline_offset": -1.2}},
            "question": "Inverse order control",
        }}],
    }}}}, "dec-inv")
    n_inv = s.settle(d_inv["aliases"]["local:n_inv"])
    assert n_inv["status"] == "SUCCEEDED", n_inv
    s.advance()
    lead = s.next_actor("run")
    brief_inv = s.brief(lead)
    obs_inv = next(o.get("observation") for o in brief_inv.get("observations") or () if o.get("node_id") == d_inv["aliases"]["local:n_inv"])
    assert obs_inv["schema"] == "gx.sensor_calibrated_series/1", obs_inv
    assert "calibrated_values" in obs_inv and "read_full_diagnostics_with" not in obs_inv

    # Module seat parity: open an ad_hoc Module with gx_query_catalog and verify identical parameter_specs & zero first-screen leak!
    opened = s.call(lead, "gx_open_module", {{
        "module_id": "ad_hoc",
        "module_version": "1",
        "round": 1,
        "focus": "Inspect sensor drift calibration capability.",
        "expected_delivery": "Sensor drift capability detail audit",
        "input_refs": [s.materials[1]],
        "capabilities": ["sensor-drift-calibration@1"],
        "tools": ["gx_task_context", "gx_query_catalog", "gx_read_artifact", "gx_decide_revision", "gx_submit_module_report"],
        "sub_budget": {{"api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 120}},
        "operation_key": "mod-b1b",
    }}, "open-mod-b1b")
    s.advance()
    mod = s.next_actor(opened["scope"])
    mod_cs = s.brief(mod).get("capability_summary") or {{}}
    assert "parameter_specs" not in json.dumps(mod_cs)
    det_mod = s.call(mod, v62_native.QUERY, {{"kind": "method", "reference": "sensor-drift-calibration@1"}}, "q-det-mod")
    assert det_mod["spec"]["parameter_specs"] == det["spec"]["parameter_specs"]
    lead = s.lead

    # v6_recipes pure-declarative parameter_specs preflight + Codex B1 3-path calibration reuse/rerun/direct bind parity (3 vs 3.0 and 1 vs True)!
    from gx_core.p0 import v6_recipes
    # Run settled deterministic nodes with window_size=3 and window_size=1 so calibration reuse genuinely returns `status == 'referenced'`!
    d_det = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Run deterministic window_size=3 and window_size=1 baselines for calibration reuse parity.",
        "evidence_refs": [s.materials[1]],
        "ops": [
            {{
                "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n_det3",
                "capability": "sensor-drift-det@1",
                "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
                "parameters": {{"baseline_offset": -1.2, "window_size": 3, "mode": "linear"}},
                "question": "Deterministic window 3 calibration baseline",
            }},
            {{
                "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n_det1",
                "capability": "sensor-drift-det@1",
                "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
                "parameters": {{"baseline_offset": -1.2, "window_size": 1, "mode": "linear"}},
                "question": "Deterministic window 1 calibration baseline",
            }},
        ],
    }}}}, "dec-det-cal")
    assert s.settle(d_det["aliases"]["local:n_det3"])["status"] == "SUCCEEDED"
    assert s.settle(d_det["aliases"]["local:n_det1"])["status"] == "SUCCEEDED"
    s.advance()
    lead = s.next_actor("run")

    rec_w3 = v6_recipes.save(s.conn, s.run_id, {{
        "title": "Sensor Drift Calibration W3",
        "recipe_id": "sensor_drift_cal_w3",
        "version": "1",
        "nodes": [
            {{"slot": "cal", "node_id": d_det["aliases"]["local:n_det3"]}},
            {{"slot": "sci", "node_id": d2["aliases"]["local:n2"]}},
        ],
        "inputs": [
            {{"name": "cal_table", "artifact_ref": s.materials[0]}},
            {{"name": "raw_readings", "artifact_ref": s.materials[1]}},
        ],
        "calibration": {{"step": "cal", "scope": "bench1b_cal"}},
    }})
    rec_w1 = v6_recipes.save(s.conn, s.run_id, {{
        "title": "Sensor Drift Calibration W1",
        "recipe_id": "sensor_drift_cal_w1",
        "version": "1",
        "nodes": [
            {{"slot": "cal", "node_id": d_det["aliases"]["local:n_det1"]}},
            {{"slot": "sci", "node_id": d2["aliases"]["local:n2"]}},
        ],
        "inputs": [
            {{"name": "cal_table", "artifact_ref": s.materials[0]}},
            {{"name": "raw_readings", "artifact_ref": s.materials[1]}},
        ],
        "calibration": {{"step": "cal", "scope": "bench1b_cal_w1"}},
    }})
    ref_w3, ref_w1 = rec_w3["reference"], rec_w1["reference"]

    # 1) Legitimate calibration hit (int 3 & int 1) -> ZERO recomputation (`status == 'referenced'`)!
    hit_w3 = v6_recipes.instantiate(s.conn, s.run_id, {{
        "recipe": ref_w3, "digest": rec_w3["digest"], "branch": "local:b_hit3", "prefix": "hit3",
        "inputs": {{"cal_table": s.materials[0], "raw_readings": s.materials[1]}},
        "calibration_scope": "bench1b_cal",
        "calibration_parameters": {{"baseline_offset": -1.2, "window_size": 3, "mode": "linear"}},
    }})
    assert hit_w3["calibration"]["status"] == "referenced", hit_w3["calibration"]
    hit_w1 = v6_recipes.instantiate(s.conn, s.run_id, {{
        "recipe": ref_w1, "digest": rec_w1["digest"], "branch": "local:b_hit1", "prefix": "hit1",
        "inputs": {{"cal_table": s.materials[0], "raw_readings": s.materials[1]}},
        "calibration_scope": "bench1b_cal_w1",
        "calibration_parameters": {{"baseline_offset": -1.2, "window_size": 1, "mode": "linear"}},
    }})
    assert hit_w1["calibration"]["status"] == "referenced", hit_w1["calibration"]

    # 2) B1 3-way parity: float 3.0 & bool True MUST fail with BYTE-IDENTICAL message across:
    #    (a) calibration_scope reuse path, (b) calibration_scope rerun path, AND (c) direct v6_jobs.bind_inputs (no custom bind)!
    cap_view = v6_jobs.authorized_method(s.conn, s.run_id, {{"capability": "sensor-drift-det@1"}})[0]
    for bad_val, exp_msg, rec_obj, match_scope in (
        (3.0, "parameter 'window_size' for sensor-drift-det@1 must be 'int', got float", rec_w3, "bench1b_cal"),
        (True, "parameter 'window_size' for sensor-drift-det@1 must be 'int', got bool", rec_w1, "bench1b_cal_w1"),
    ):
        # (a) Reuse-match scope
        try:
            v6_recipes.instantiate(s.conn, s.run_id, {{
                "recipe": rec_obj["reference"], "digest": rec_obj["digest"], "branch": "local:b_reuse_bad", "prefix": "rb",
                "inputs": {{"cal_table": s.materials[0], "raw_readings": s.materials[1]}},
                "calibration_scope": match_scope,
                "calibration_parameters": {{"baseline_offset": -1.2, "window_size": bad_val, "mode": "linear"}},
            }})
            raise AssertionError(f"Reuse path failed to reject window_size={{bad_val!r}}")
        except SchemaInvalid as exc:
            assert exc.message == exp_msg, (exc.message, exp_msg)
        # (b) Rerun scope
        try:
            v6_recipes.instantiate(s.conn, s.run_id, {{
                "recipe": rec_obj["reference"], "digest": rec_obj["digest"], "branch": "local:b_rerun_bad", "prefix": "rr",
                "inputs": {{"cal_table": s.materials[0], "raw_readings": s.materials[1]}},
                "calibration_scope": "different_scope_rerun",
                "calibration_parameters": {{"baseline_offset": -1.2, "window_size": bad_val, "mode": "linear"}},
            }})
            raise AssertionError(f"Rerun path failed to reject window_size={{bad_val!r}}")
        except SchemaInvalid as exc:
            assert exc.message == exp_msg, (exc.message, exp_msg)
        # (c) Direct v6_jobs.bind_inputs (pure-declarative default bind path)
        try:
            v6_jobs.bind_inputs(
                s.conn, s.run_id, "sensor-drift-det@1", cap_view,
                [s.materials[1]], {{"baseline_offset": -1.2, "window_size": bad_val, "mode": "linear"}},
                writable=False, input_role_order=["raw_readings"],
            )
            raise AssertionError(f"Direct bind_inputs failed to reject window_size={{bad_val!r}}")
        except SchemaInvalid as exc:
            assert exc.message == exp_msg, (exc.message, exp_msg)

    # Also out-of-range calibration_parameters refused with byte-identical message!
    try:
        v6_recipes.instantiate(s.conn, s.run_id, {{
            "recipe": ref_w3, "digest": rec_w3["digest"], "branch": "local:b_rec_bad", "prefix": "rec_bad",
            "inputs": {{"cal_table": s.materials[0], "raw_readings": s.materials[1]}},
            "calibration_parameters": {{"baseline_offset": 999.0}},
        }})
        raise AssertionError("Expected v6_recipes.instantiate to refuse out-of-range baseline_offset=999.0")
    except SchemaInvalid as exc:
        assert exc.message == "parameter 'baseline_offset' for sensor-drift-det@1 must be <= 50.0, got 999.0", exc.message

    # State 3: Missing required raw_readings -> REFUSED
    try:
        s.call(lead, v6_native.DECIDE, {{"decision": {{
            "rationale": "Missing raw_readings", "evidence_refs": [s.materials[0]],
            "ops": [{{
                "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n3",
                "capability": "sensor-drift-calibration@1",
                "inputs": [{{"role": "calibration_table", "ref": s.materials[0]}}],
                "parameters": {{"baseline_offset": -1.2}}, "question": "Missing required input",
            }}],
        }}}}, "dec-s3")
        raise AssertionError("Expected refusal for missing raw_readings")
    except SchemaInvalid:
        pass

    # State 4: Missing required default-free baseline_offset -> REFUSED
    try:
        s.call(lead, v6_native.DECIDE, {{"decision": {{
            "rationale": "Missing baseline_offset", "evidence_refs": [s.materials[1]],
            "ops": [{{
                "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n4",
                "capability": "sensor-drift-calibration@1",
                "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
                "parameters": {{}}, "question": "Missing required param",
            }}],
        }}}}, "dec-s4")
        raise AssertionError("Expected refusal for missing baseline_offset")
    except SchemaInvalid as exc:
        assert "missing required parameter 'baseline_offset'" in exc.message, exc.message

    # State 5: Invalid bool window_size -> REFUSED
    try:
        s.call(lead, v6_native.DECIDE, {{"decision": {{
            "rationale": "Bool window_size", "evidence_refs": [s.materials[1]],
            "ops": [{{
                "op": "add_node", "branch": d1["aliases"]["local:b1"], "node": "local:n5",
                "capability": "sensor-drift-calibration@1",
                "inputs": [{{"role": "raw_readings", "ref": s.materials[1]}}],
                "parameters": {{"baseline_offset": -1.2, "window_size": True}}, "question": "Bool param",
            }}],
        }}}}, "dec-s5")
        raise AssertionError("Expected refusal for bool window_size")
    except SchemaInvalid as exc:
        assert "must be 'int', got bool" in exc.message, exc.message

print("BENCHMARK_1B_LEAD_5STATE_OK")
"""
            p_lead = subprocess.run([sys.executable, "-B", "-c", lead_direct], cwd=str(td_path), env=lead_env, text=True, capture_output=True, timeout=60)
            self.assertEqual(p_lead.returncode, 0, p_lead.stderr + p_lead.stdout)
            self.assertIn("BENCHMARK_1B_LEAD_5STATE_OK", p_lead.stdout)

    def test_05_benchmark3_biophys_v6_zero_project_historical_isolation_and_four_zero(self):
        """Benchmark 3: isolated biophys-filter@1.5.0 (0 project()) byte-identical to @1.4.0, historical uninstall/@7 isolation, 32768/32769 B, Four-Zero."""
        bio_140 = GX_H / "plugins" / "installed" / "org.gx.biophys-filter" / "1.4.0"
        m140 = json.loads((bio_140 / "methods" / "rosetta-interface-filter.json").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # Build isolated candidate `org.gx.biophys-filter@1.5.0` (`rosetta-interface-filter@6`, ZERO project()!)
            pkg150 = td_path / "biophys_150"
            (pkg150 / "methods").mkdir(parents=True)
            (pkg150 / "job-scripts").mkdir(parents=True)
            shutil.copy2(bio_140 / "job-scripts" / "rosetta_interface_v5.py", pkg150 / "job-scripts" / "rosetta_interface_v5.py")
            shutil.copy2(bio_140 / "catalog_taxonomy.json", pkg150 / "catalog_taxonomy.json")
            # Update taxonomy key @5 -> @6
            tax150 = (pkg150 / "catalog_taxonomy.json").read_text(encoding="utf-8").replace("rosetta-interface-filter@5", "rosetta-interface-filter@6")
            (pkg150 / "catalog_taxonomy.json").write_text(tax150, encoding="utf-8")

            m150 = json.loads(json.dumps(m140))
            m150["manifest"]["version"] = "6"
            m150["manifest"]["source"]["path"] = "{harness}/plugins/installed/org.gx.biophys-filter/1.5.0/job-scripts/rosetta_interface_v5.py"
            mc150 = m150["manifest"]["applicable_domain"]["gx.method_contract/1"]
            mc150["parameter_specs"] = {
                "filter_set": {"type": "str", "choices": ["default", "relaxed", "peptide", "peptide_relaxed", "no"]},
                "relax_repeats": {"type": "int", "min": 1},
                "candidate_id": {"type": "str"},
                "scoring_role": {"type": "str", "choices": ["derived_candidate", "baseline_control"]},
            }
            mc150["summary_projection"] = {
                "match_schema_prefix": "gx.candidate_cohort/",
                "copy_keys": ["schema", "cohort_id", "target_id", "produced_by", "denominators", "limitations"],
                "pluck_lists": {"candidate_ids": {"source": "candidates", "field": "candidate_id"}},
                "static_fields": {"read_full_cohort_with": "gx_read_artifact"},
            }
            (pkg150 / "methods" / "rosetta-interface-filter.json").write_text(ids.canonical_json(m150) + "\n", encoding="utf-8")

            # Thin plugin.py (Codex B3): preserves FULL cross-input anti-spoofing + 3rd-input object-type check from 1.4.0,
            # removing ONLY _parameters (replaced by declarative parameter_specs) and project() (replaced by summary_projection)!
            (pkg150 / "plugin.py").write_text(
                '"""Isolated Benchmark 3 candidate (`rosetta-interface-filter@6`): 0 project(), 0 _parameters(), full cross-input type guard."""\n'
                'METHOD = "rosetta-interface-filter@6"\n'
                'def describe(capability):\n'
                '    if capability != METHOD:\n'
                '        raise ValueError(f"Unknown capability {capability!r}")\n'
                '    return {"required_governed_roles": ["target_spec"]}\n'
                'def _check_cohort_binding(ctx, refs, params, *, producers=None):\n'
                '    prods = producers or {}\n'
                '    if params.get("scoring_role", "derived_candidate") == "derived_candidate":\n'
                '        if len(refs) != 3:\n'
                '            raise ValueError(\n'
                '                "missing_candidate_cohort: scoring_role=\'derived_candidate\' requires 3 inputs "\n'
                '                "[structure, target_spec, candidate_cohort]; use scoring_role=\'baseline_control\' for baseline scoring."\n'
                '            )\n'
                '        if refs[2] == refs[1]:\n'
                '            raise ValueError("candidate_cohort_spoof_blocked: cannot alias target_spec as candidate_cohort")\n'
                '        if isinstance(refs[2], str) and refs[2] not in prods:\n'
                '            try:\n'
                '                doc = ctx.read_json(refs[2])\n'
                '            except Exception:\n'
                '                doc = None\n'
                '            if isinstance(doc, dict) and str(doc.get("schema") or "").startswith("gx.target_spec/"):\n'
                '                raise ValueError("candidate_cohort_spoof_blocked: 3rd input is gx.target_spec/* rather than gx.candidate_cohort/*")\n'
                'def validate(ctx, capability, inputs, parameters, *, producers):\n'
                '    if len(inputs) not in (2, 3):\n'
                '        raise ValueError("Supply [structure, target_spec, candidate_cohort] (or [structure, target_spec] for baseline_control)")\n'
                '    _check_cohort_binding(ctx, inputs, parameters, producers=producers)\n'
                'def bind(ctx, capability, refs, parameters):\n'
                '    if len(refs) not in (2, 3):\n'
                '        raise ValueError("Supply 3 inputs [structure, target_spec, candidate_cohort] (or 2 for baseline_control)")\n'
                '    _check_cohort_binding(ctx, refs, parameters)\n'
                '    if len(refs) == 2:\n'
                '        return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)\n'
                '    return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[2]}, dict(parameters)\n'
                'def register(ctx):\n'
                '    ctx.capabilities.add_manifest("methods/rosetta-interface-filter.json")\n'
                '    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, describe=describe)\n',
                encoding="utf-8",
            )
            gxp150 = json.loads((bio_140 / "gx_plugin.json").read_text(encoding="utf-8"))
            gxp150["version"] = "1.5.0"
            gxp150["extensions"] = [
                {"id": "rosetta-interface-filter", "contract": "capability", "version": "6"},
                {"id": "rosetta-interface-filter@6", "contract": "goal_method", "version": "6"},
            ]
            (pkg150 / "gx_plugin.json").write_text(ids.canonical_json(gxp150) + "\n", encoding="utf-8")
            sha150 = plugin_catalog.package_digest(pkg150)

            # Build a newer @1.6.0 (`rosetta-interface-filter@7`) with a DIFFERENT summary_projection to prove historical @6 NEVER leaks @7!
            pkg160 = td_path / "biophys_160"
            shutil.copytree(pkg150, pkg160)
            m160 = json.loads((pkg160 / "methods" / "rosetta-interface-filter.json").read_text(encoding="utf-8"))
            m160["manifest"]["version"] = "7"
            m160["manifest"]["source"]["path"] = "{harness}/plugins/installed/org.gx.biophys-filter/1.6.0/job-scripts/rosetta_interface_v5.py"
            m160["manifest"]["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["static_fields"] = {
                "read_full_cohort_with": "NEW_V7_SHOULD_NEVER_APPEAR_IN_V6_HISTORY",
            }
            (pkg160 / "methods" / "rosetta-interface-filter.json").write_text(ids.canonical_json(m160) + "\n", encoding="utf-8")
            (pkg160 / "plugin.py").write_text(
                (pkg150 / "plugin.py").read_text(encoding="utf-8").replace("rosetta-interface-filter@6", "rosetta-interface-filter@7"),
                encoding="utf-8",
            )
            (pkg160 / "catalog_taxonomy.json").write_text(tax150.replace("@6", "@7"), encoding="utf-8")
            gxp160 = json.loads((pkg150 / "gx_plugin.json").read_text(encoding="utf-8"))
            gxp160["version"] = "1.6.0"
            gxp160["extensions"] = [
                {"id": "rosetta-interface-filter", "contract": "capability", "version": "7"},
                {"id": "rosetta-interface-filter@7", "contract": "goal_method", "version": "7"},
            ]
            (pkg160 / "gx_plugin.json").write_text(ids.canonical_json(gxp160) + "\n", encoding="utf-8")
            sha160 = plugin_catalog.package_digest(pkg160)

            iso_home, iso_inst, iso_wp = _build_isolated_station(td_path / "iso_b3", [(pkg150, sha150)])

            # Run real `v6_goal._brief` parity & historical isolation probe in isolated station
            b3_probe = f"""
import json, shutil
from pathlib import Path
from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import manifest as cap_manifest, registry as cap_registry, shipped
from gx_core.domain import ids
from gx_core.p0 import capability_views, cli, harness_policy, operator, v6_goal
from gx_core.persistence import records, store
from gx_core.plugins import catalog as plugin_catalog, goal as goal_plugins, loader as plugin_loader

import gx_core
config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_home)!r}).resolve()), gx_core.__file__

cohort_payload = {{
    "schema": "gx.candidate_cohort/4",
    "cohort_id": "coh_b3_001",
    "target_id": "TGT_DEMO",
    "produced_by": {{"capability": "rosetta-interface-filter@6", "version": "6"}},
    "denominators": {{"filters_applied": 8, "filters_passed": 7, "receptor_mutations": 0}},
    "candidates": [
        {{"candidate_id": "cand_01", "score": -12.4, "heavy_blob": "x" * 200}},
        {{"candidate_id": "cand_02", "score": -10.1, "heavy_blob": "y" * 200}},
    ],
    "limitations": "Offline benchmark fixture.",
    "extra_unprojected_detail": "MUST_BE_STRIPPED",
}}
nonmatch_payload = {{"schema": "gx.other_doc/1", "raw_flag": True, "payload": [1, 2, 3]}}

# Helper: run real v6_goal._brief against a settled node referencing `payload_bytes` for either @5 (1.4.0 project()) or @6 (1.5.0 summary_projection)
state = Path({str(td_path / 'b3_state')!r})
state.mkdir(parents=True, exist_ok=True)
conn = store.open_store(state / "gx.db")
try:
    from gx_core.p0 import schema as p0_schema
    p0_schema.install(conn)
    ctx = operator.local_context(conn)
    reg = plugin_loader.bootstrap(Path({str(iso_inst)!r}), Path({str(iso_wp)!r}), selected=[
        ("org.gx.biophys-filter", "1.4.0"),
        ("org.gx.biophys-filter", "1.5.0"),
    ])
    assert reg.failures == {{}}, reg.failures
    p140 = reg.get("org.gx.biophys-filter", "1.4.0")
    p150 = reg.get("org.gx.biophys-filter", "1.5.0")
    # Confirm 1.4.0 has hand-written project() while 1.5.0 has ZERO project()!
    gm140 = p140.contributions.goal_methods["rosetta-interface-filter@5"]
    gm150 = p150.contributions.goal_methods["rosetta-interface-filter@6"]
    assert gm140.project is not None
    assert gm150.project is None

    # Codex B3: Paired cross-input parity between @1.4.0 and @1.5.0 across BOTH validate() and bind():
    # (1) same-ref alias, (2) distinct-ref wrong-type (2nd target_spec as 3rd input), (3) distinct-ref valid candidate_cohort!
    _docs = {{
        "gxa_target_1": {{"schema": "gx.target_spec/1", "target_id": "T1"}},
        "gxa_target_2": {{"schema": "gx.target_spec/1", "target_id": "T2"}},
        "gxa_cohort_1": cohort_payload,
    }}
    _mock_ctx = type("_MockCtx", (), {{"read_json": staticmethod(lambda ref: _docs[ref])}})()
    _base_params = {{"filter_set": "default", "relax_repeats": 1, "candidate_id": "c1", "scoring_role": "derived_candidate"}}
    for bad_refs, label in (
        (["gxa_struct_1", "gxa_target_1", "gxa_target_1"], "same_ref_alias"),
        (["gxa_struct_1", "gxa_target_1", "gxa_target_2"], "distinct_ref_wrong_type"),
    ):
        for gm, cap_name in ((gm140, "rosetta-interface-filter@5"), (gm150, "rosetta-interface-filter@6")):
            for fn_name in ("validate", "bind"):
                try:
                    if fn_name == "validate":
                        gm.validate(_mock_ctx, cap_name, bad_refs, dict(_base_params), producers={{}})
                    else:
                        gm.bind(_mock_ctx, cap_name, bad_refs, dict(_base_params))
                    raise AssertionError(f"{{cap_name}} {{fn_name}} failed to reject {{label}}")
                except ValueError as exc:
                    assert "candidate_cohort_spoof_blocked" in str(exc), (cap_name, fn_name, label, exc)
    valid_refs = ["gxa_struct_1", "gxa_target_1", "gxa_cohort_1"]
    for gm, cap_name in ((gm140, "rosetta-interface-filter@5"), (gm150, "rosetta-interface-filter@6")):
        gm.validate(_mock_ctx, cap_name, valid_refs, dict(_base_params), producers={{}})
        b_map, b_par = gm.bind(_mock_ctx, cap_name, valid_refs, dict(_base_params))
        assert b_map == {{"structure": "gxa_struct_1", "target_spec": "gxa_target_1", "candidate_cohort": "gxa_cohort_1"}}
        assert b_par["scoring_role"] == "derived_candidate"

    # Register both bundles in gx.db assets table cleanly (exact canonical content_ref + submit_asset lifecycle)
    def _register_bundle_asset(pkg, cap_ref):
        bundle = shipped._package_bundle(pkg, "methods/rosetta-interface-filter.json")
        m = bundle["manifest"]
        es_path = Path({str(iso_home)!r}) / bundle["entry_script"]["path"]
        a_es = ArtifactService(conn).publish_bytes(namespace="capabilities", rel_path=bundle["entry_script"]["path"], run_id=None, kind="capability_script", data=es_path.read_bytes())
        bundle["entry_script"]["artifact_ref"] = a_es.artifact_ref
        sha = cap_manifest.content_sha256(bundle)
        from gx_core.governance import assets as gov_assets
        content_ref = gov_assets.publish_content(ctx, bundle)
        gov_assets.submit_asset(
            ctx,
            kind=cap_registry.ASSET_KIND,
            manifest=m,
            content_ref=content_ref,
            origin="IMPORTED",
            source={{"installed_package": {{"id": pkg.pin.id, "version": pkg.pin.version}}}},
        )
        return sha, bundle

    sha_m5, _ = _register_bundle_asset(p140, "rosetta-interface-filter@5")
    sha_m6, _ = _register_bundle_asset(p150, "rosetta-interface-filter@6")

    def _create_run_with_settled_obs(run_key, pkg, cap_ver, m_sha, raw_bytes):
        run_budget = {{"job_submissions": 5, "worker_tasks": 5, "cpu_seconds": 60, "api_calls": 5, "tokens": 10000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1}}
        ws_budget = {{"job_submissions": 100, "worker_tasks": 100, "cpu_seconds": 1200, "api_calls": 100, "tokens": 200000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 10}}
        mat = Path({str(td_path / 'mat_b3.txt')!r})
        mat.write_text("dummy\\n")
        spec = {{
            "project": "proj_b3",
            "mode": "goal",
            "objective": "Benchmark 3 summary projection parity.",
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "research_effort": "medium",
            "run_budget": run_budget, "workspace_budget": ws_budget, "turn_token_budget": 1000,
            "capabilities": [shipped.GRID],
            "input_files": [{{"path": str(mat), "role": "grid"}}],
        }}
        snap = cli.start(conn, state, spec, run_key=run_key)
        rid = snap["run_id"]
        # Attach provider metadata for cap_ver into capability_catalog so goal_plugins.method resolves it
        closure = goal_plugins.dependency_closure(reg.plugins.values(), pkg)
        run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()
        doc = json.loads(run_row[0])
        doc["inputs"]["capability_catalog"].append({{
            "capability_version": cap_ver,
            "portable_sha256": m_sha,
            "plugin": {{"id": pkg.pin.id, "version": pkg.pin.version, "sha256": pkg.pin.digest}},
            "provider_closure": [{{"id": p.pin.id, "version": p.pin.version, "sha256": p.pin.digest}} for p in closure],
        }})
        arts = ArtifactService(conn)
        art = arts.publish_bytes(namespace=rid, rel_path=f"out/{{run_key}}.json", run_id=rid, kind="gx_candidate_cohort", media_type="application/json", data=raw_bytes)
        im_art = arts.publish_bytes(namespace=rid, rel_path=f"in/{{run_key}}_im.json", run_id=rid, kind="input_manifest", media_type="application/json", data=b"{{}}")
        cap_id, cap_v = cap_ver.split("@", 1)
        jid = f"gxj_{{run_key}}"
        nid = f"gxn_{{run_key}}"
        with store.transaction(conn):
            conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(doc), rid))
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                "VALUES(?, ?, ?, ?, 'SUCCEEDED', ?, ?, ?, '2026-12-17T00:00:00Z')",
                (jid, rid, cap_id, cap_v, f"idem_{{run_key}}", json.dumps({{"manifest_sha256": m_sha}}), im_art.artifact_ref),
            )
            store.append_event(
                conn, run_id=rid, kind="v6.node.settled", actor="test", subject_kind="node", subject_id=nid,
                payload={{"node_id": nid, "job_id": jid, "status": "SUCCEEDED", "result_ref": art.artifact_ref, "sha256": art.sha256}},
            )
        return rid, nid

    def _fresh_brief(rid):
        return v6_goal._prepare_brief(conn, rid)[6]

    raw_cohort = json.dumps(cohort_payload).encode("utf-8")
    rid5, nid5 = _create_run_with_settled_obs("b3_v5", p140, "rosetta-interface-filter@5", sha_m5, raw_cohort)
    rid6, nid6 = _create_run_with_settled_obs("b3_v6", p150, "rosetta-interface-filter@6", sha_m6, raw_cohort)

    ev5 = next(o for o in _fresh_brief(rid5)["observations"] if o["node_id"] == nid5)
    assert "observation" in ev5, f"ev5 missing observation: {{ev5}}"
    obs5 = ev5["observation"]
    ev6 = next(o for o in _fresh_brief(rid6)["observations"] if o["node_id"] == nid6)
    assert "observation" in ev6, f"ev6 missing observation: {{ev6}}"
    obs6 = ev6["observation"]
    # 1) Byte-for-byte identical canonical_json summary vs 1.4.0 hand-written project()!
    assert ids.canonical_json(obs6) == ids.canonical_json(obs5), f"Mismatch:\\n@5={{obs5}}\\n@6={{obs6}}"
    assert obs6["candidate_ids"] == ["cand_01", "cand_02"]
    assert obs6["read_full_cohort_with"] == "gx_read_artifact"
    assert "extra_unprojected_detail" not in obs6

    # 2) Non-matching schema pass-through
    rid_nm, nid_nm = _create_run_with_settled_obs("b3_nm", p150, "rosetta-interface-filter@6", sha_m6, json.dumps(nonmatch_payload).encode("utf-8"))
    obs_nm = next(o["observation"] for o in _fresh_brief(rid_nm)["observations"] if o["node_id"] == nid_nm)
    assert obs_nm == nonmatch_payload

    # 3) Exact 32,768 B vs 32,769 B inline projection boundary!
    base_32k = json.dumps({{**cohort_payload, "pad": ""}}).encode("utf-8")
    pad_len = 32_768 - len(base_32k)
    bytes_32768 = json.dumps({{**cohort_payload, "pad": "a" * pad_len}}).encode("utf-8")
    bytes_32769 = json.dumps({{**cohort_payload, "pad": "a" * (pad_len + 1)}}).encode("utf-8")
    assert len(bytes_32768) == 32_768 and len(bytes_32769) == 32_769
    rid_ok32, nid_ok32 = _create_run_with_settled_obs("b3_32768", p150, "rosetta-interface-filter@6", sha_m6, bytes_32768)
    rid_over32, nid_over32 = _create_run_with_settled_obs("b3_32769", p150, "rosetta-interface-filter@6", sha_m6, bytes_32769)
    ev_32768 = next(o for o in _fresh_brief(rid_ok32)["observations"] if o["node_id"] == nid_ok32)
    ev_32769 = next(o for o in _fresh_brief(rid_over32)["observations"] if o["node_id"] == nid_over32)
    assert "observation" in ev_32768 and ev_32768["observation"]["candidate_ids"] == ["cand_01", "cand_02"]
    assert "observation" not in ev_32769 and ev_32769.get("read_with") == "gx_read_artifact" and ev_32769.get("bytes") == 32_769

    # 4) UNINSTALL org.gx.biophys-filter@1.5.0 AND INSTALL newer @1.6.0 (@7)
    wp_doc = json.loads(Path({str(iso_wp)!r}).read_text(encoding="utf-8"))
    wp_doc["plugins"] = [r for r in wp_doc["plugins"] if r["path"] != "org.gx.biophys-filter/1.5.0"]
    shutil.rmtree(Path({str(iso_inst)!r}) / "org.gx.biophys-filter" / "1.5.0")
    dest160 = Path({str(iso_inst)!r}) / "org.gx.biophys-filter" / "1.6.0"
    shutil.copytree(Path({str(pkg160)!r}), dest160)
    wp_doc["plugins"].append({{"path": "org.gx.biophys-filter/1.6.0", "sha256": {sha160!r}}})
    Path({str(iso_wp)!r}).write_text(json.dumps(wp_doc, indent=2) + "\\n", encoding="utf-8")
    # Also register @7 in assets table
    reg160 = plugin_loader.bootstrap(Path({str(iso_inst)!r}), Path({str(iso_wp)!r}), selected=[("org.gx.biophys-filter", "1.6.0")])
    _register_bundle_asset(reg160.get("org.gx.biophys-filter", "1.6.0"), "rosetta-interface-filter@7")

    # 5) Create bad-sha and missing-asset runs for cold-host testing
    rid_badsha, nid_badsha = _create_run_with_settled_obs("b3_badsha", p150, "rosetta-interface-filter@6", "f" * 64, raw_cohort)
    rid_noasset, nid_noasset = _create_run_with_settled_obs("b3_noasset", p150, "rosetta-interface-filter@99", "a" * 64, raw_cohort)
    (state / "b3_meta.json").write_text(json.dumps({{
        "rid6": rid6, "nid6": nid6, "obs6_canon": ids.canonical_json(obs6),
        "rid_badsha": rid_badsha, "nid_badsha": nid_badsha,
        "rid_noasset": rid_noasset, "nid_noasset": nid_noasset,
    }}), encoding="utf-8")
finally:
    conn.close()
print("BENCHMARK_3_PHASE1_OK")
"""
            b3_env = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_home}:{ROOT}"}
            p_b3 = subprocess.run([sys.executable, "-B", "-c", b3_probe], cwd=str(td_path), env=b3_env, text=True, capture_output=True, timeout=60)
            self.assertEqual(p_b3.returncode, 0, p_b3.stderr + p_b3.stdout)
            self.assertIn("BENCHMARK_3_PHASE1_OK", p_b3.stdout)

            # COLD-HOST SUBPROCESS (zero _restore lru_cache!): verify archived @6 stays BYTE-EXACT after uninstalling @1.5.0 & installing @1.6.0 (@7),
            # AND ContentHashMismatch / CapabilityNotApproved report honest unavailable without falling back to @7!
            b3_cold_probe = f"""
import json
from pathlib import Path
from gx_core import config
from gx_core.domain import ids
from gx_core.p0 import v6_goal
from gx_core.persistence import store

import gx_core
config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_home)!r}).resolve()), gx_core.__file__
state = Path({str(td_path / 'b3_state')!r})
meta = json.loads((state / "b3_meta.json").read_text(encoding="utf-8"))
conn = store.open_store(state / "gx.db")
try:
    obs6_cold = next(o["observation"] for o in v6_goal._prepare_brief(conn, meta["rid6"])[6]["observations"] if o["node_id"] == meta["nid6"])
    assert ids.canonical_json(obs6_cold) == meta["obs6_canon"], "Cold-host uninstall/@7 changed archived @6 summary!"
    assert "NEW_V7_SHOULD_NEVER_APPEAR_IN_V6_HISTORY" not in json.dumps(obs6_cold)

    ev_badsha = next(o for o in v6_goal._prepare_brief(conn, meta["rid_badsha"])[6]["observations"] if o["node_id"] == meta["nid_badsha"])
    assert "observation" not in ev_badsha and ev_badsha.get("unavailable", {{}}).get("reason") == "CONTENT_HASH_MISMATCH", ev_badsha

    ev_noasset = next(o for o in v6_goal._prepare_brief(conn, meta["rid_noasset"])[6]["observations"] if o["node_id"] == meta["nid_noasset"])
    assert "observation" not in ev_noasset and ev_noasset.get("unavailable", {{}}).get("reason") == "CAPABILITY_NOT_APPROVED", ev_noasset
finally:
    conn.close()
print("BENCHMARK_3_COLD_HOST_ISOLATION_OK")
"""
            p_b3_cold = subprocess.run([sys.executable, "-B", "-c", b3_cold_probe], cwd=str(td_path), env=b3_env, text=True, capture_output=True, timeout=60)
            self.assertEqual(p_b3_cold.returncode, 0, p_b3_cold.stderr + p_b3_cold.stdout)
            self.assertIn("BENCHMARK_3_COLD_HOST_ISOLATION_OK", p_b3_cold.stdout)

        # Four-Zero & zero-drift checks on production repo paths!
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        static_idx = GX_H / "config" / "static_catalog_index.json"
        self.assertEqual(hashlib.sha256(static_idx.read_bytes()).hexdigest(), EXPECTED_STATIC_INDEX_SHA256)
        pyc_plugins = list((GX_H / "plugins").rglob("*.pyc"))
        self.assertEqual(len(pyc_plugins), 0, f"Found .pyc under plugins: {pyc_plugins}")
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")


if __name__ == "__main__":
    unittest.main()
