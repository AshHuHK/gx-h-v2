"""Step 10 Batch 2 Stage 2A acceptance tests (B2-C1, B2-C4, and B2-C9)."""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for _p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as capability_contract, manifest as manifest_mod, shipped
from gx_core.errors import IdempotencyConflict, SchemaInvalid
from gx_core.p0 import catalog_index, python_transform, v62_catalog
from gx_core.plugins import goal as goal_plugins, static_catalog_index
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step10_batch1_a0_a1_c_b1 import (
    FROZEN_8_COND_LITERALS,
    FROZEN_36_CORE_PAIRS,
    KNOWN_DOMAIN_LITERALS,
)


BASELINE_5729 = "5729af74016d2afaceb440cc4f75abcac9ef9615"
EXPECTED_FROZEN_CONTRACT_COMBINED = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"


def _scan_core_imports_and_literals() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    core_root = HARNESS_ROOT / "gx_core"
    pairs: set[tuple[str, str]] = set()
    cond_lits: set[tuple[str, str]] = set()
    for py_path in sorted(core_root.rglob("*.py")):
        rel = str(py_path.relative_to(core_root))
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name.startswith(("adapters.", "gx_struct_math", "gx_bio_entity")) or name == "adapters":
                        pairs.add((rel, name))
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                if mod.startswith(("adapters.", "gx_struct_math", "gx_bio_entity")) or mod == "adapters":
                    pairs.add((rel, mod))
            elif isinstance(node, (ast.If, ast.IfExp, ast.While)):
                for sub in ast.walk(node.test):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        low = sub.value.lower()
                        for lit in KNOWN_DOMAIN_LITERALS:
                            if lit in low:
                                cond_lits.add((rel, lit))
    return pairs, cond_lits


class Step10Batch2Stage2ATests(unittest.TestCase):
    def test_01_b2_c1_object_type_syntax_projection_reserved_keys_and_zero_contract_drift(self) -> None:
        """B2-C1: PICK_OPTION_1 (gx.method_contract/1) zero contracts/ drift, algebra, single-source projection, and describe() guard."""
        # 1) Machine assertion (Claude AMEND C1-a): zero bytes changed in contracts/ and frozen digest unchanged!
        diff_contracts = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", BASELINE_5729, "--", "gx-h/contracts/"],
        )
        self.assertEqual(diff_contracts, b"", "B2-C1 PICK_OPTION_1 requires 0 bytes changed in gx-h/contracts/")
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            EXPECTED_FROZEN_CONTRACT_COMBINED,
            "contract_digest()['__combined__'] MUST NOT drift in Stage 2A",
        )
        self.assertIn("output_summary", capability_contract.CONTRACT_RESERVED_KEYS)
        self.assertIn("outputs", capability_contract.CONTRACT_RESERVED_KEYS)

        # 2) Domain-agnostic syntax & compatibility algebra
        self.assertEqual(capability_contract.parse_object_type("meter.time_series/1"), ("meter", "time_series", 1))
        self.assertEqual(capability_contract.parse_object_type("geochem.isotope_ratio/2"), ("geochem", "isotope_ratio", 2))
        self.assertTrue(capability_contract.object_types_compatible("meter.time_series/1", "meter.time_series/1"))
        self.assertFalse(capability_contract.object_types_compatible("meter.time_series/1", "meter.time_series/2"))
        self.assertFalse(capability_contract.object_types_compatible("meter.time_series/1", "meter.balance/1"))
        self.assertIsNone(capability_contract.object_types_compatible(None, "meter.time_series/1"))
        self.assertIsNone(capability_contract.object_types_compatible("meter.time_series/1", None))
        for bad in ("", "bio/1", "Bio.Struct/1", "meter.ts/0", "meter.ts", "meter.ts/1.0", "meter/1", 123):
            with self.assertRaises(SchemaInvalid, msg=f"Should reject invalid object_type {bad!r}"):
                capability_contract.validate_object_type(bad)

        # 3) Real meter bundle in-memory round-trip: legacy omission vs typed input/output + portable_digest change
        from gx_core.plugins import loader as plugin_loader
        reg = plugin_loader.bootstrap(selected=[("org.gx.meter-energy-audit", "1.0.0")])
        meter_pkg = next(p for p in reg.plugins.values() if p.pin.id == "org.gx.meter-energy-audit")
        legacy_bundle = shipped._package_bundle(meter_pkg, "methods/meter-energy-balance.json")
        raw_manifest = deepcopy(legacy_bundle["manifest"])

        def _make_bundle(m_doc: dict) -> dict:
            out = deepcopy(legacy_bundle)
            out["manifest"] = m_doc
            if isinstance(out.get("entry_script"), dict):
                out["entry_script"].setdefault("artifact_ref", "gxa_test_script_00000001")
            return out

        self.assertEqual(manifest_mod.bundle_problems(_make_bundle(deepcopy(raw_manifest))), [])
        legacy_compiled = capability_contract.compile_contract(legacy_bundle["manifest"])
        for slot_spec in legacy_compiled.catalog_slot_specs():
            self.assertNotIn("object_type", slot_spec, "Legacy bundle must strictly omit object_type (never null)")
        legacy_card = v62_catalog.card_from_bundle(legacy_bundle, shipped.portable_digest(legacy_bundle))
        for out_entry in legacy_card["outputs"]:
            self.assertNotIn("object_type", out_entry)
        legacy_summary = v62_catalog._method_summary(legacy_card)
        for out_entry in legacy_summary["outputs"]:
            self.assertNotIn("object_type", out_entry)

        # Now add input_slots (ONLY object_type on a required slot -> Codex R03 trap!) + output_slots (brand-new domain!)
        in_roles = manifest_mod.ordered_input_roles(raw_manifest)
        self.assertTrue(in_roles)
        first_role = in_roles[0]
        first_out = raw_manifest["outputs"][0]["name"]

        typed_v1 = deepcopy(raw_manifest)
        typed_v1.setdefault("applicable_domain", {})["gx.method_contract/1"] = {
            "input_slots": {first_role: {"object_type": "geochem.telemetry_series/1"}},
            "output_slots": {first_out: {"object_type": "geochem.balance_report/1"}},
        }
        bundle_v1 = _make_bundle(typed_v1)
        self.assertEqual(manifest_mod.bundle_problems(bundle_v1), [])
        dig_v1 = shipped.portable_digest(bundle_v1)

        compiled_v1 = capability_contract.compile_contract(typed_v1)
        slot0 = compiled_v1.slot(first_role)
        self.assertIsNotNone(slot0)
        self.assertTrue(slot0.required, "Required slot declaring ONLY object_type must stay required=True!")
        self.assertEqual(slot0.object_type, "geochem.telemetry_series/1")
        self.assertEqual(compiled_v1.output_object_types(), {first_out: "geochem.balance_report/1"})
        spec0 = next(s for s in compiled_v1.catalog_slot_specs() if s["role"] == first_role)
        self.assertEqual(spec0["object_type"], "geochem.telemetry_series/1")
        for other in compiled_v1.catalog_slot_specs():
            if other["role"] != first_role:
                self.assertNotIn("object_type", other)

        # Single-source output projection across card_from_bundle, _public_card, _method_summary
        card_v1 = v62_catalog.card_from_bundle(bundle_v1, dig_v1, metric_contract=True)
        self.assertEqual(card_v1["outputs"][0]["name"], first_out)
        self.assertEqual(card_v1["outputs"][0]["object_type"], "geochem.balance_report/1")
        for out_item in card_v1["outputs"][1:]:
            self.assertNotIn("object_type", out_item)
        sum_v1 = v62_catalog._method_summary(card_v1)
        self.assertEqual(sum_v1["outputs"][0]["object_type"], "geochem.balance_report/1")

        # Changing output object_type /1 -> /2 MUST change portable_digest while keeping outer schema valid!
        typed_v2 = deepcopy(typed_v1)
        typed_v2["applicable_domain"]["gx.method_contract/1"]["output_slots"][first_out]["object_type"] = "geochem.balance_report/2"
        bundle_v2 = _make_bundle(typed_v2)
        self.assertEqual(manifest_mod.bundle_problems(bundle_v2), [])
        self.assertNotEqual(shipped.portable_digest(bundle_v2), dig_v1)

        # Negative validation checks: unknown output name, bad syntax, unknown extra field, grouped_item without {inputs.json}
        bad_out = deepcopy(typed_v1)
        bad_out["applicable_domain"]["gx.method_contract/1"]["output_slots"]["no_such_output.json"] = {"object_type": "geochem.x/1"}
        self.assertTrue(any("unknown output name" in p for p in manifest_mod.bundle_problems(_make_bundle(bad_out))))

        bad_ot = deepcopy(typed_v1)
        bad_ot["applicable_domain"]["gx.method_contract/1"]["input_slots"][first_role]["object_type"] = "Bad.Type/0"
        self.assertTrue(any("invalid object_type" in p for p in manifest_mod.bundle_problems(_make_bundle(bad_ot))))

        bad_extra = deepcopy(typed_v1)
        bad_extra["applicable_domain"]["gx.method_contract/1"]["output_slots"][first_out]["extra_key"] = 1
        self.assertTrue(any("unknown field" in p for p in manifest_mod.bundle_problems(_make_bundle(bad_extra))))

        bad_grouped = deepcopy(typed_v1)
        bad_grouped["applicable_domain"]["gx.method_contract/1"]["grouped_item_object_type"] = "geochem.item/1"
        self.assertTrue(any("{inputs.json}" in p for p in manifest_mod.bundle_problems(_make_bundle(bad_grouped))))

        # 4) Codex R03 describe() overwrite counterexample: output_summary & outputs cannot be hijacked!
        descriptor = {
            "capability_version": "meter-energy-balance@1",
            "portable_sha256": dig_v1,
            "method": typed_v1["method_card"],
            "inputs": list(in_roles),
            "outputs": capability_contract.project_manifest_outputs(typed_v1),
            "output_summary": capability_contract.project_output_summary(
                typed_v1["outputs"],
                output_object_types=capability_contract.manifest_output_object_types(typed_v1),
            ),
            "applicable_domain": typed_v1["applicable_domain"],
        }
        rogue_extra = {
            "output_summary": [{"name": "alternate.json", "kind": "file:json"}],
            "outputs": [{"name": "alternate.json", "kind": "file:json"}],
            "advisory_note": "kept",
        }
        descriptor.update({k: v for k, v in rogue_extra.items() if k not in capability_contract.CONTRACT_RESERVED_KEYS})
        self.assertEqual(descriptor["advisory_note"], "kept")
        self.assertEqual(descriptor["outputs"][0]["name"], first_out)
        self.assertEqual(descriptor["output_summary"][0]["name"], first_out)
        self.assertEqual(descriptor["output_summary"][0]["object_type"], "geochem.balance_report/1")
        # Even if a legacy dict somehow had a stale output_summary, _public_card & _method_summary prefer compiled outputs!
        tampered_row = {**descriptor, "output_summary": [{"name": "alternate.json", "kind": "file:json"}]}
        self.assertEqual(v62_catalog._public_card(tampered_row)["outputs"][0]["name"], first_out)
        self.assertEqual(v62_catalog._public_card(tampered_row)["outputs"][0]["object_type"], "geochem.balance_report/1")
        self.assertEqual(v62_catalog._method_summary(tampered_row)["outputs"][0]["name"], first_out)
        self.assertEqual(v62_catalog._method_summary(tampered_row)["outputs"][0]["object_type"], "geochem.balance_report/1")

        # 5) Static catalog index pinned at PROJECTION_VERSION == 4 and loads cleanly
        self.assertEqual(static_catalog_index.PROJECTION_VERSION, 4)
        loaded_idx = static_catalog_index.load_valid(HARNESS_ROOT, config.CONFIG_DIR)
        self.assertIsNotNone(loaded_idx, "Rebuilt static_catalog_index.json must validate cleanly at PROJECTION_VERSION=4")
        self.assertEqual(loaded_idx["projection_version"], 4)

        # 6) End-to-end isolated static-index cold-read round-trip for a brand-new domain (`geochem.*`)
        #    proving zero edits to gx_core/ or contracts/!
        from gx_core.plugins import catalog as plugin_catalog
        with tempfile.TemporaryDirectory() as td_idx:
            root = Path(td_idx)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            inst_root = root / "plugins/installed"
            pkg_dir = inst_root / "org.gx.geochem-demo/1.0.0"
            (pkg_dir / "methods").mkdir(parents=True)
            (pkg_dir / "scripts").mkdir(parents=True)
            run_script = pkg_dir / "scripts/run.py"
            run_script.write_text("import sys; print('ok')\n", encoding="utf-8")
            run_sha = hashlib.sha256(run_script.read_bytes()).hexdigest()
            (pkg_dir / "plugin.py").write_text(
                "def register(ctx):\n"
                "    ctx.capabilities.add_manifest('methods/geochem-ratio.json')\n",
                encoding="utf-8",
            )
            geo_manifest = deepcopy(raw_manifest)
            geo_manifest["capability_id"] = "geochem-isotope-ratio"
            geo_manifest["version"] = "1"
            geo_manifest["source"] = {
                "path": "{harness}/plugins/installed/org.gx.geochem-demo/1.0.0/scripts/run.py",
                "sha256": run_sha,
            }
            geo_manifest["entry"]["argv_template"] = [
                "{env.python}", "-I", "-B", "{entry_script}", f"{{in.{first_role}}}", "{out.dir}",
            ]
            for out_item in geo_manifest.get("outputs") or ():
                if isinstance(out_item, dict) and "source_roles" in out_item:
                    out_item["source_roles"] = [first_role]
            geo_manifest["applicable_domain"] = {
                "gx.method_contract/1": {
                    "input_slots": {first_role: {"object_type": "geochem.sample_spectra/1"}},
                    "output_slots": {first_out: {"object_type": "geochem.isotope_ratio/1"}},
                }
            }
            (pkg_dir / "methods/geochem-ratio.json").write_text(
                json.dumps({"manifest": geo_manifest, "entry_script": "scripts/run.py"}, indent=2),
                encoding="utf-8",
            )
            (pkg_dir / "gx_plugin.json").write_text(
                json.dumps({
                    "id": "org.gx.geochem-demo",
                    "version": "1.0.0",
                    "api_version": "1.0",
                    "kind": "tool_provider",
                    "entrypoint": "plugin:register",
                    "gx_compat": ">=3.0,<4.0",
                    "dependencies": [],
                    "extensions": [{"id": "geochem-isotope-ratio", "contract": "capability", "version": "1"}],
                    "description": "Brand-new domain cold-read proof requiring zero gx_core/contracts edits.",
                }, indent=2),
                encoding="utf-8",
            )
            pkg_sha = plugin_catalog.package_digest(pkg_dir)
            (cfg_dir / "workflow_packages.json").write_text(
                json.dumps({
                    "plugins": [{"path": "org.gx.geochem-demo/1.0.0", "sha256": pkg_sha}],
                    "archived_plugins": [],
                    "research_method_collections": {},
                }, indent=2),
                encoding="utf-8",
            )
            for fname in ("goal_provider_compatibility.json", "shipped.json", "method_card_taxonomy.json",
                          "version_routing.json", "science_site_access.json"):
                src_f = config.CONFIG_DIR / fname
                if src_f.is_file():
                    (cfg_dir / fname).write_bytes(src_f.read_bytes())
            idx_doc = static_catalog_index.build_index(HARNESS_ROOT, cfg_dir, install_root=inst_root)
            static_catalog_index.write_index(idx_doc, config_dir=cfg_dir)
            static_catalog_index.clear_caches()
            cold_doc = static_catalog_index.load_valid(HARNESS_ROOT, cfg_dir, install_root=inst_root)
            self.assertIsNotNone(cold_doc)
            geo_row = next(
                (m for m in cold_doc["active_methods"] if m.get("capability_version") == "geochem-isotope-ratio@1"),
                None,
            )
            self.assertIsNotNone(geo_row, f"missing geochem row; unavailable={cold_doc.get('active_unavailable')} providers={cold_doc.get('providers')}")
            geo_slot = next(s for s in geo_row["input_slot_specs"] if s["role"] == first_role)
            self.assertEqual(geo_slot["object_type"], "geochem.sample_spectra/1")
            self.assertTrue(geo_slot["required"])
            geo_out = next(o for o in geo_row["outputs"] if o["name"] == first_out)
            self.assertEqual(geo_out["object_type"], "geochem.isotope_ratio/1")

    def test_02_b2_c4_python_transform_decoupled_strict_subset_domain_mount_and_roles(self) -> None:
        """B2-C4: strict <36/<8 subset ratchet, zero gx_struct_math in python_transform, disabled-lib cold start, roles & object_type."""
        # 1) Full-AST strict proper subset ratchet (36 -> 35 pairs, 8 -> 7 cond literals)
        actual_pairs, actual_lits = _scan_core_imports_and_literals()
        expected_pairs = FROZEN_36_CORE_PAIRS - {("p0/python_transform.py", "gx_struct_math")}
        expected_lits = FROZEN_8_COND_LITERALS - {("p0/python_transform.py", "gx_struct_math")}
        self.assertEqual(actual_pairs, expected_pairs, f"Expected exact 35 pairs; delta={actual_pairs ^ expected_pairs}")
        self.assertLess(len(actual_pairs), len(FROZEN_36_CORE_PAIRS))
        self.assertEqual(actual_lits, expected_lits, f"Expected exact 7 cond literals; delta={actual_lits ^ expected_lits}")
        self.assertLess(len(actual_lits), len(FROZEN_8_COND_LITERALS))
        pt_src = (HARNESS_ROOT / "gx_core/p0/python_transform.py").read_text(encoding="utf-8")
        self.assertNotIn("gx_struct_math", pt_src, "gx_core/p0/python_transform.py must contain ZERO gx_struct_math references")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "pt_study"
            d1 = Path(td) / "dir_a"
            d2 = Path(td) / "dir_b"
            d1.mkdir()
            d2.mkdir()
            # Two DIFFERENT artifacts with the EXACT SAME basename `sample.json`!
            f1 = d1 / "sample.json"
            f2 = d2 / "sample.json"
            f1.write_text(json.dumps({"label": "alpha", "value": 10.0}), encoding="utf-8")
            f2.write_text(json.dumps({"label": "beta", "value": 25.0}), encoding="utf-8")

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.ARTIFACT_ANALYSIS],
                    "input_files": [
                        {"role": "sample_a", "path": str(f1)},
                        {"role": "sample_b", "path": str(f2)},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                mats = [m for m in brief.get("materials") or () if m.get("role") in ("sample_a", "sample_b")]
                by_role = {m["role"]: m["artifact_ref"] for m in mats}
                ref_a, ref_b = by_role["sample_a"], by_role["sample_b"]

                # 2) Disabled domain packs cold-start: ordinary transform succeeds, GX_DOMAIN_LIB_DIRS absent, formal_metric fails closed!
                with patch.dict(os.environ, {"GX_DISABLE_DOMAIN_PACKS": "1"}):
                    code_nolib = (
                        "import json, os\n"
                        "has_sm = True\n"
                        "try:\n"
                        "    import gx_struct_math\n"
                        "except ImportError:\n"
                        "    has_sm = False\n"
                        "has_core = True\n"
                        "try:\n"
                        "    import gx_core\n"
                        "except ImportError:\n"
                        "    has_core = False\n"
                        "a = json.load(open(INPUT_PATH_BY_ROLE['first']))\n"
                        "b = json.load(open(INPUT_PATH_BY_ROLE['second']))\n"
                        "json.dump({'has_sm': has_sm, 'has_core': has_core, "
                        "'env_dirs': os.environ.get('GX_DOMAIN_LIB_DIRS', ''), 'sum': a['value'] + b['value'], "
                        "'labels': [a['label'], b['label']]}, open(OUTPUT_PATH, 'w'))\n"
                    )
                    res_nolib = s.call(
                        s.lead,
                        "gx_python_transform",
                        {
                            "inputs": [ref_a, ref_b],
                            "input_roles": {"first": 0, "second": ref_b},
                            "code": code_nolib,
                            "output_filename": "sum_nolib.json",
                            "output_object_type": "meter.sum_summary/1",
                            "operation_key": "pt-role-sum-1",
                        },
                        "pt-2a-nolib",
                    )
                    self.assertEqual(res_nolib["artifact_class"], "derived_transform")
                    self.assertEqual(res_nolib["object_type"], "meter.sum_summary/1")
                    self.assertEqual(res_nolib["input_roles"]["first"]["artifact_ref"], ref_a)
                    self.assertEqual(res_nolib["input_roles"]["second"]["artifact_ref"], ref_b)
                    out_doc = json.loads(ArtifactService(s.conn).read_bytes(res_nolib["artifact_ref"]))
                    self.assertFalse(out_doc["has_sm"])
                    self.assertFalse(out_doc["has_core"])
                    self.assertEqual(out_doc["env_dirs"], "")
                    self.assertEqual(out_doc["labels"], ["alpha", "beta"])
                    self.assertEqual(out_doc["sum"], 35.0)

                    # Formal metric submission under disabled domain packs fails closed!
                    with self.assertRaises(SchemaInvalid) as ctx_unavail:
                        s.call(
                            s.lead,
                            "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema': 'gx.formal_metric_submission/1', 'operator_name': 'op1', "
                                    f"'operator_version': 'v1', 'input_ref': {ref_a!r}, 'result': {{'x': 1}}}}, open(OUTPUT_PATH, 'w'))\n"
                                ),
                                "output_filename": "fm_unavail.json",
                            },
                            "pt-2a-fm-unavail",
                        )
                    self.assertEqual(ctx_unavail.exception.details["reason"], "formal_metric_library_unavailable")

                # 3) Idempotency: exact retry reuses; swapping roles or changing output_object_type conflicts!
                with patch.dict(os.environ, {"GX_DISABLE_DOMAIN_PACKS": "1"}):
                    res_retry = s.call(
                        s.lead,
                        "gx_python_transform",
                        {
                            "inputs": [ref_a, ref_b],
                            "input_roles": {"first": 0, "second": ref_b},
                            "code": code_nolib,
                            "output_filename": "sum_nolib.json",
                            "output_object_type": "meter.sum_summary/1",
                            "operation_key": "pt-role-sum-1",
                        },
                        "pt-2a-retry",
                    )
                    self.assertTrue(res_retry.get("reused"))
                    self.assertEqual(res_retry["artifact_ref"], res_nolib["artifact_ref"])
                    with self.assertRaises(IdempotencyConflict):
                        s.call(
                            s.lead,
                            "gx_python_transform",
                            {
                                "inputs": [ref_a, ref_b],
                                "input_roles": {"first": 1, "second": ref_a},
                                "code": code_nolib,
                                "output_filename": "sum_nolib.json",
                                "output_object_type": "meter.sum_summary/1",
                                "operation_key": "pt-role-sum-1",
                            },
                            "pt-2a-role-swap-conflict",
                        )

                # 4) Two legal roles bound to the SAME physical artifact_ref + downstream object_type propagation + duplicate physical inputs refused
                res_dual_role = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [res_nolib["artifact_ref"]],
                        "input_roles": {"baseline": 0, "target": res_nolib["artifact_ref"]},
                        "code": (
                            "import json\n"
                            "assert INPUT_BY_ROLE['baseline']['artifact_ref'] == INPUT_BY_ROLE['target']['artifact_ref']\n"
                            "assert INPUT_BY_ROLE['baseline']['object_type'] == 'meter.sum_summary/1'\n"
                            "json.dump({'same_ref': True, 'in_ot': INPUTS[0]['object_type']}, open(OUTPUT_PATH, 'w'))\n"
                        ),
                        "output_filename": "dual_role.json",
                    },
                    "pt-2a-dual-role",
                )
                dual_doc = json.loads(ArtifactService(s.conn).read_bytes(res_dual_role["artifact_ref"]))
                self.assertEqual(dual_doc, {"same_ref": True, "in_ot": "meter.sum_summary/1"})

                with self.assertRaises(SchemaInvalid) as ctx_dup:
                    s.call(
                        s.lead,
                        "gx_python_transform",
                        {
                            "inputs": [ref_a, ref_a],
                            "code": "open(OUTPUT_PATH, 'w').write('ok')",
                            "output_filename": "dup.txt",
                        },
                        "pt-2a-dup-in",
                    )
                self.assertEqual(ctx_dup.exception.details["reason"], "duplicate_physical_input_ref")

                # 5) Generalized read-only Domain Pack mount exposes gx_bio_entity (and blocks gx_core)
                #    + pluggable non-bio formal metric provider works without touching gx_core!
                def _recompute_geochem(op_name, in_path, ref_path, params):
                    doc = json.loads(Path(in_path).read_text(encoding="utf-8"))
                    return {"scaled_val": float(doc["value"]) * float(params.get("factor", 1.0))}

                python_transform.register_formal_metric_provider(
                    "geochem.verifier/1.0.0",
                    operators={"scale_check": {"required_fields": ["scaled_val"]}},
                    recompute=_recompute_geochem,
                )
                try:
                    res_dp = s.call(
                        s.lead,
                        "gx_python_transform",
                        {
                            "inputs": [ref_a],
                            "code": (
                                "import json, gx_bio_entity\n"
                                "core_blocked = False\n"
                                "try:\n"
                                "    import gx_core\n"
                                "except ImportError:\n"
                                "    core_blocked = True\n"
                                "assert core_blocked\n"
                                "doc = json.load(open(INPUTS[0]['path']))\n"
                                "payload = {\n"
                                "  'schema': 'gx.formal_metric_submission/1',\n"
                                "  'operator_name': 'scale_check',\n"
                                "  'operator_version': 'geochem.verifier/1.0.0',\n"
                                f"  'input_ref': {ref_a!r},\n"
                                "  'params': {'factor': 2.5},\n"
                                "  'result': {'scaled_val': doc['value'] * 2.5},\n"
                                "}\n"
                                "json.dump(payload, open(OUTPUT_PATH, 'w'))\n"
                            ),
                            "output_filename": "geochem_formal.json",
                        },
                        "pt-2a-geochem-ok",
                    )
                    self.assertTrue(res_dp["formal_metric_verification"]["verified"])
                    self.assertEqual(res_dp["formal_metric_verification"]["operator_version"], "geochem.verifier/1.0.0")
                    self.assertAlmostEqual(res_dp["formal_metric_verification"]["recomputed_summary"]["scaled_val"], 25.0)
                finally:
                    python_transform.unregister_formal_metric_provider("geochem.verifier/1.0.0")


if __name__ == "__main__":
    unittest.main()
