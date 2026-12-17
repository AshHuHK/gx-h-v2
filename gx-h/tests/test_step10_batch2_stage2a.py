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
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from gx_core.p0 import catalog_index, python_transform, research_topics, v62_catalog
from gx_core.persistence import store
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
        # Include mixed gx.science-domain/1 + gx.method_contract/1 (with private verifier!) per Codex R02 #3
        typed_v1["applicable_domain"] = {
            "schema": "gx.science-domain/1",
            "inputs": {first_role: {"media_types": ["application/json"]}},
            "gx.method_contract/1": {
                "verifier": {"id": "secret_internal_verifier"},
                "input_slots": {first_role: {"object_type": "geochem.telemetry_series/1"}},
                "output_slots": {first_out: {"object_type": "geochem.balance_report/1"}},
            },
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

        # Single-source output & input projection across card_from_bundle, _public_card, _method_summary:
        # preserves scientific input constraints while strictly stripping internal gx.method_contract/1!
        card_v1 = v62_catalog.card_from_bundle(bundle_v1, dig_v1, metric_contract=True)
        self.assertEqual(card_v1["outputs"][0]["name"], first_out)
        self.assertEqual(card_v1["outputs"][0]["object_type"], "geochem.balance_report/1")
        self.assertEqual(card_v1.get("input_object_types"), {first_role: "geochem.telemetry_series/1"})
        self.assertEqual((card_v1.get("applicable_domain") or {}).get("schema"), "gx.science-domain/1")
        self.assertEqual((card_v1.get("applicable_domain") or {}).get("inputs"), {first_role: {"media_types": ["application/json"]}})
        self.assertNotIn("gx.method_contract/1", card_v1.get("applicable_domain") or {})
        self.assertNotIn("secret_internal_verifier", json.dumps(card_v1))
        for out_item in card_v1["outputs"][1:]:
            self.assertNotIn("object_type", out_item)
        sum_v1 = v62_catalog._method_summary(card_v1)
        self.assertEqual(sum_v1["outputs"][0]["object_type"], "geochem.balance_report/1")
        self.assertEqual(sum_v1.get("input_object_types"), {first_role: "geochem.telemetry_series/1"})
        self.assertNotIn("input_object_types", legacy_card)
        self.assertNotIn("grouped_item_object_type", legacy_card)
        self.assertNotIn("input_object_types", v62_catalog._method_summary(legacy_card))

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
            "input_object_types": {first_role: "spoof.type/99"},
            "grouped_item_object_type": "spoof.group/99",
            "advisory_note": "kept",
        }
        descriptor["input_object_types"] = {first_role: "geochem.telemetry_series/1"}
        descriptor.update({k: v for k, v in rogue_extra.items() if k not in capability_contract.CONTRACT_RESERVED_KEYS})
        self.assertEqual(descriptor["advisory_note"], "kept")
        self.assertEqual(descriptor["outputs"][0]["name"], first_out)
        self.assertEqual(descriptor["output_summary"][0]["name"], first_out)
        self.assertEqual(descriptor["output_summary"][0]["object_type"], "geochem.balance_report/1")
        self.assertEqual(descriptor["input_object_types"], {first_role: "geochem.telemetry_series/1"})
        self.assertNotIn("grouped_item_object_type", descriptor)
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
                "schema": "gx.science-domain/1",
                "inputs": {first_role: {"media_types": ["application/json"]}},
                "gx.method_contract/1": {
                    "verifier": {"id": "secret_geo_verifier"},
                    "input_slots": {first_role: {"object_type": "geochem.sample_spectra/1"}},
                    "output_slots": {first_out: {"object_type": "geochem.isotope_ratio/1"}},
                },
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
            # Codex R01 #3 & R02 #3: public cards, cold-read choice cards, and summaries MUST expose input major version
            # and scientific input rules while NEVER leaking internal gx.method_contract/1 (verifier, etc.)!
            self.assertEqual(geo_row.get("input_object_types"), {first_role: "geochem.sample_spectra/1"})
            self.assertNotIn("gx.method_contract/1", geo_row.get("applicable_domain") or {})
            self.assertNotIn("secret_geo_verifier", json.dumps(geo_row))
            pub_geo = v62_catalog._public_card(geo_row, metric_contract=False)
            self.assertEqual(pub_geo.get("input_object_types"), {first_role: "geochem.sample_spectra/1"})
            self.assertEqual((pub_geo.get("applicable_domain") or {}).get("schema"), "gx.science-domain/1")
            self.assertNotIn("gx.method_contract/1", pub_geo.get("applicable_domain") or {})
            self.assertNotIn("secret_geo_verifier", json.dumps(pub_geo))
            choices_geo = v62_catalog._choice_cards_from_index(
                cold_doc,
                {
                    "geochem-isotope-ratio@1": {
                        "digest": geo_row["portable_sha256"],
                        "provider": geo_row["provider"],
                    }
                },
            )
            self.assertEqual(len(choices_geo), 1)
            self.assertEqual(choices_geo[0].get("input_object_types"), {first_role: "geochem.sample_spectra/1"})
            self.assertEqual(choices_geo[0]["outputs"][0]["object_type"], "geochem.isotope_ratio/1")
            self.assertEqual((choices_geo[0].get("applicable_domain") or {}).get("schema"), "gx.science-domain/1")
            self.assertNotIn("gx.method_contract/1", choices_geo[0].get("applicable_domain") or {})
            self.assertNotIn("secret_geo_verifier", json.dumps(choices_geo[0]))
            self.assertEqual(
                v62_catalog._method_summary(geo_row).get("input_object_types"),
                {first_role: "geochem.sample_spectra/1"},
            )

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
        # Claude R01 C1: frozen gx_struct_math directory MUST stay 0 bytes changed vs b4fa0133!
        diff_sm = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "b4fa0133", "--", "gx-h/gx_libs/gx_struct_math"],
            text=True,
        )
        self.assertEqual(diff_sm, "", "Frozen gx_libs/gx_struct_math MUST remain 0 bytes changed vs b4fa0133")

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

                # 6) Codex R01 #1a: control-filename (`_gx_input_roles.json`) AND 3-file fallback collision
                #    (`2_data.csv`, `data.csv`, `data.csv`) MUST stage into distinct slot paths with exact SHAs!
                ctrl_dir = Path(td) / "ctrl_col"
                tri_dir0 = Path(td) / "tri0"
                tri_dir1 = Path(td) / "tri1"
                tri_dir2 = Path(td) / "tri2"
                for d in (ctrl_dir, tri_dir0, tri_dir1, tri_dir2):
                    d.mkdir()
                p_ctrl = ctrl_dir / "_gx_input_roles.json"
                p_ctrl.write_text(json.dumps({"value": 7}), encoding="utf-8")
                p_t0 = tri_dir0 / "2_data.csv"
                p_t1 = tri_dir1 / "data.csv"
                p_t2 = tri_dir2 / "data.csv"
                p_t0.write_text("col\n100\n", encoding="utf-8")
                p_t1.write_text("col\n200\n", encoding="utf-8")
                p_t2.write_text("col\n300\n", encoding="utf-8")
                with ResearchStudy(
                    Path(td) / "pt_collision_study",
                    spec_updates={
                        "research_effort": "quick",
                        "capabilities": [],
                        "input_files": [
                            {"path": str(p_ctrl), "role": "material"},
                            {"path": str(p_t0), "role": "material"},
                            {"path": str(p_t1), "role": "material"},
                            {"path": str(p_t2), "role": "material"},
                        ],
                    },
                ) as s_col:
                    r_ctrl, r_t0, r_t1, r_t2 = s_col.materials
                    # 6a) `_gx_input_roles.json` as input + input_roles={"raw": 0}
                    res_ctrl = s_col.call(
                        s_col.lead,
                        "gx_python_transform",
                        {
                            "inputs": [r_ctrl],
                            "input_roles": {"raw": 0},
                            "code": (
                                "import hashlib, json, os\n"
                                "raw_bytes = open(INPUT_PATH_BY_ROLE['raw'], 'rb').read()\n"
                                "doc = json.loads(raw_bytes.decode('utf-8'))\n"
                                "assert doc == {'value': 7}, f'unexpected content: {doc}'\n"
                                "assert os.path.basename(INPUT_PATH_BY_ROLE['raw']) == '_gx_input_roles.json'\n"
                                "assert INPUT_PATH_BY_ROLE['raw'] != os.environ['GX_INPUT_ROLES_JSON']\n"
                                "json.dump({'sha': hashlib.sha256(raw_bytes).hexdigest(), 'val': doc['value']}, open(OUTPUT_PATH, 'w'))\n"
                            ),
                            "output_filename": "ctrl_ok.json",
                        },
                        "pt-2a-ctrl-collision",
                    )
                    ctrl_out = json.loads(ArtifactService(s_col.conn).read_bytes(res_ctrl["artifact_ref"]))
                    self.assertEqual(ctrl_out["val"], 7)
                    self.assertEqual(ctrl_out["sha"], hashlib.sha256(p_ctrl.read_bytes()).hexdigest())

                    # 6b) Codex R01 #1a + R02 #1: 3-file basename collision (`2_data.csv`, `data.csv`, `data.csv`)
                    #     AND legacy dual same-basename INPUT_BY_NAME read (`a/data.csv`=10, `b/data.csv`=25 -> sum=35)!
                    res_tri = s_col.call(
                        s_col.lead,
                        "gx_python_transform",
                        {
                            "inputs": [r_t0, r_t1, r_t2],
                            "input_roles": {"first": 0, "second": 1, "third": 2, "dup_first": r_t0},
                            "code": (
                                "import hashlib, json\n"
                                "paths = [INPUT_PATH_BY_ROLE[k] for k in ('first', 'second', 'third')]\n"
                                "assert len(set(paths)) == 3, f'path collision: {paths}'\n"
                                "assert INPUT_PATH_BY_ROLE['dup_first'] == INPUT_PATH_BY_ROLE['first']\n"
                                "assert len(INPUT_BY_NAME) == 3, f'INPUT_BY_NAME collapsed aliases: {list(INPUT_BY_NAME)}'\n"
                                "by_name_shas = [hashlib.sha256(open(INPUT_BY_NAME[x['filename']], 'rb').read()).hexdigest() for x in INPUTS]\n"
                                "by_idx_shas = [hashlib.sha256(open(x['path'], 'rb').read()).hexdigest() for x in INPUTS]\n"
                                "assert by_name_shas == by_idx_shas, f'by_name != by_idx: {by_name_shas} vs {by_idx_shas}'\n"
                                "shas = {k: hashlib.sha256(open(INPUT_PATH_BY_ROLE[k], 'rb').read()).hexdigest() for k in ('first', 'second', 'third', 'dup_first')}\n"
                                "shas['by_name_shas'] = by_name_shas\n"
                                "json.dump(shas, open(OUTPUT_PATH, 'w'))\n"
                            ),
                            "output_filename": "tri_ok.json",
                        },
                        "pt-2a-tri-collision",
                    )
                    tri_out = json.loads(ArtifactService(s_col.conn).read_bytes(res_tri["artifact_ref"]))
                    self.assertEqual(tri_out["first"], hashlib.sha256(p_t0.read_bytes()).hexdigest())
                    self.assertEqual(tri_out["dup_first"], tri_out["first"])
                    self.assertEqual(tri_out["second"], hashlib.sha256(p_t1.read_bytes()).hexdigest())
                    self.assertEqual(tri_out["third"], hashlib.sha256(p_t2.read_bytes()).hexdigest())
                    self.assertEqual(tri_out["by_name_shas"], [tri_out["first"], tri_out["second"], tri_out["third"]])

                    # 6c) Legacy INPUT_BY_NAME sum on two identical-basename inputs (`data.csv` & `data.csv`)
                    res_legacy_name = s_col.call(
                        s_col.lead,
                        "gx_python_transform",
                        {
                            "inputs": [r_t1, r_t2],
                            "code": (
                                "import json\n"
                                "vals_seq = [int(open(INPUT_BY_NAME[x['filename']]).read().splitlines()[1]) for x in INPUTS]\n"
                                "vals_map = sum(int(open(v).read().splitlines()[1]) for v in INPUT_BY_NAME.values())\n"
                                "json.dump({'vals_seq': vals_seq, 'vals_map': vals_map}, open(OUTPUT_PATH, 'w'))\n"
                            ),
                            "output_filename": "legacy_name.json",
                        },
                        "pt-2a-legacy-by-name",
                    )
                    leg_doc = json.loads(ArtifactService(s_col.conn).read_bytes(res_legacy_name["artifact_ref"]))
                    self.assertEqual(leg_doc, {"vals_seq": [200, 300], "vals_map": 500})

                # 7) Codex R01 #1b: strict required-field formal comparator (array mismatch, recomputed missing, unsupported type)
                def _recompute_array(op_name, in_path, ref_path, params):
                    mode = params.get("mode", "full")
                    if mode == "missing_field":
                        return {"n": 2}
                    if mode == "unsupported_type":
                        return {"n": 2, "values": {11, 22}}
                    return {"n": 2, "values": [11, 22]}

                python_transform.register_formal_metric_provider(
                    "geochem.array_check/1.0.0",
                    operators={"vec_check": {"required_fields": ["n", "values"]}},
                    recompute=_recompute_array,
                )
                try:
                    # 7a) Matching array succeeds and verifies BOTH required fields
                    res_arr_ok = s.call(
                        s.lead,
                        "gx_python_transform",
                        {
                            "inputs": [ref_a],
                            "code": (
                                "import json\n"
                                "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'vec_check',"
                                "'operator_version':'geochem.array_check/1.0.0',"
                                f"'input_ref':{ref_a!r},'params':{{'mode':'full'}},'result':{{'n':2,'values':[11,22]}}}}, open(OUTPUT_PATH,'w'))\n"
                            ),
                            "output_filename": "arr_ok.json",
                        },
                        "pt-2a-arr-ok",
                    )
                    self.assertEqual(res_arr_ok["formal_metric_verification"]["verified_fields"], ["n", "values"])

                    # 7b) Mismatched required array MUST fail (never silently skipped!)
                    with self.assertRaises(SchemaInvalid) as ctx_arr_bad:
                        s.call(
                            s.lead,
                            "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'vec_check',"
                                    "'operator_version':'geochem.array_check/1.0.0',"
                                    f"'input_ref':{ref_a!r},'params':{{'mode':'full'}},'result':{{'n':2,'values':[80,90]}}}}, open(OUTPUT_PATH,'w'))\n"
                                ),
                                "output_filename": "arr_bad.json",
                            },
                            "pt-2a-arr-bad",
                        )
                    self.assertEqual(ctx_arr_bad.exception.details["reason"], "formal_metric_recomputation_mismatch")

                    # 7c) Recomputed missing required field MUST fail closed!
                    with self.assertRaises(SchemaInvalid) as ctx_rec_miss:
                        s.call(
                            s.lead,
                            "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'vec_check',"
                                    "'operator_version':'geochem.array_check/1.0.0',"
                                    f"'input_ref':{ref_a!r},'params':{{'mode':'missing_field'}},'result':{{'n':2,'values':[11,22]}}}}, open(OUTPUT_PATH,'w'))\n"
                                ),
                                "output_filename": "arr_miss.json",
                            },
                            "pt-2a-arr-miss",
                        )
                    self.assertEqual(ctx_rec_miss.exception.details["reason"], "formal_metric_recomputed_missing_required_fields")

                    # 7d) Unsupported comparison type in required field MUST fail closed!
                    with self.assertRaises(SchemaInvalid) as ctx_unsup:
                        s.call(
                            s.lead,
                            "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'vec_check',"
                                    "'operator_version':'geochem.array_check/1.0.0',"
                                    f"'input_ref':{ref_a!r},'params':{{'mode':'unsupported_type'}},'result':{{'n':2,'values':[11,22]}}}}, open(OUTPUT_PATH,'w'))\n"
                                ),
                                "output_filename": "arr_unsup.json",
                            },
                            "pt-2a-arr-unsup",
                        )
                    self.assertEqual(ctx_unsup.exception.details["reason"], "formal_metric_unsupported_field_type")

                    # 7e) Codex R02 #2: exact integer comparison (>2**53 nanosecond timestamps), nested dicts, and mixed int/float precision!
                    def _recompute_precision(op_name, in_path, ref_path, params):
                        kind = params["kind"]
                        if kind == "ns_arr":
                            return {"ticks": [1700000000000000000]}
                        if kind == "pow53":
                            return {"ticks": [2**53]}
                        if kind == "nested":
                            return {"meta": {"ts": 1700000000000000000, "ok": True}}
                        if kind == "mixed_big":
                            return {"ticks": [float(2**53)]}
                        if kind == "mixed_small":
                            return {"ticks": [10.0, 10.0000005]}
                        raise ValueError(kind)

                    python_transform.register_formal_metric_provider(
                        "geochem.precision/1.0.0",
                        operators={
                            "ticks_op": {"required_fields": ["ticks"]},
                            "nested_op": {"required_fields": ["meta"]},
                        },
                        recompute=_recompute_precision,
                    )
                    try:
                        # Different nanosecond ints in array MUST reject!
                        with self.assertRaises(SchemaInvalid) as ctx_ns_bad:
                            s.call(
                                s.lead, "gx_python_transform",
                                {
                                    "inputs": [ref_a],
                                    "code": (
                                        "import json\n"
                                        "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'ticks_op',"
                                        "'operator_version':'geochem.precision/1.0.0',"
                                        f"'input_ref':{ref_a!r},'params':{{'kind':'ns_arr'}},"
                                        "'result':{'ticks':[1700000000000000001]}}, open(OUTPUT_PATH,'w'))\n"
                                    ),
                                    "output_filename": "ns_bad.json",
                                },
                                "pt-2a-ns-bad",
                            )
                        self.assertEqual(ctx_ns_bad.exception.details["reason"], "formal_metric_recomputation_mismatch")

                        # Exact nanosecond int match MUST succeed!
                        res_ns_ok = s.call(
                            s.lead, "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'ticks_op',"
                                    "'operator_version':'geochem.precision/1.0.0',"
                                    f"'input_ref':{ref_a!r},'params':{{'kind':'ns_arr'}},"
                                    "'result':{'ticks':[1700000000000000000]}}, open(OUTPUT_PATH,'w'))\n"
                                ),
                                "output_filename": "ns_ok.json",
                            },
                            "pt-2a-ns-ok",
                        )
                        self.assertTrue(res_ns_ok["formal_metric_verification"]["verified"])

                        # 2**53 vs 2**53+1 MUST reject!
                        with self.assertRaises(SchemaInvalid) as ctx_p53:
                            s.call(
                                s.lead, "gx_python_transform",
                                {
                                    "inputs": [ref_a],
                                    "code": (
                                        "import json\n"
                                        "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'ticks_op',"
                                        "'operator_version':'geochem.precision/1.0.0',"
                                        f"'input_ref':{ref_a!r},'params':{{'kind':'pow53'}},"
                                        f"'result':{{'ticks':[{2**53 + 1}]}}}}, open(OUTPUT_PATH,'w'))\n"
                                    ),
                                    "output_filename": "p53_bad.json",
                                },
                                "pt-2a-p53-bad",
                            )
                        self.assertEqual(ctx_p53.exception.details["reason"], "formal_metric_recomputation_mismatch")

                        # Nested dict large int mismatch MUST reject!
                        with self.assertRaises(SchemaInvalid) as ctx_nested:
                            s.call(
                                s.lead, "gx_python_transform",
                                {
                                    "inputs": [ref_a],
                                    "code": (
                                        "import json\n"
                                        "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'nested_op',"
                                        "'operator_version':'geochem.precision/1.0.0',"
                                        f"'input_ref':{ref_a!r},'params':{{'kind':'nested'}},"
                                        "'result':{'meta':{'ts':1700000000000000001,'ok':True}}}, open(OUTPUT_PATH,'w'))\n"
                                    ),
                                    "output_filename": "nested_bad.json",
                                },
                                "pt-2a-nested-bad",
                            )
                        self.assertEqual(ctx_nested.exception.details["reason"], "formal_metric_recomputation_mismatch")

                        # Mixed int (2**53+1) vs float(2**53) MUST reject (preserves exact integer precision)!
                        with self.assertRaises(SchemaInvalid) as ctx_mix_big:
                            s.call(
                                s.lead, "gx_python_transform",
                                {
                                    "inputs": [ref_a],
                                    "code": (
                                        "import json\n"
                                        "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'ticks_op',"
                                        "'operator_version':'geochem.precision/1.0.0',"
                                        f"'input_ref':{ref_a!r},'params':{{'kind':'mixed_big'}},"
                                        f"'result':{{'ticks':[{2**53 + 1}]}}}}, open(OUTPUT_PATH,'w'))\n"
                                    ),
                                    "output_filename": "mix_big_bad.json",
                                },
                                "pt-2a-mix-big-bad",
                            )
                        self.assertEqual(ctx_mix_big.exception.details["reason"], "formal_metric_recomputation_mismatch")

                        # Mixed int vs float within 1e-6 tolerance MUST succeed!
                        res_mix_ok = s.call(
                            s.lead, "gx_python_transform",
                            {
                                "inputs": [ref_a],
                                "code": (
                                    "import json\n"
                                    "json.dump({'schema':'gx.formal_metric_submission/1','operator_name':'ticks_op',"
                                    "'operator_version':'geochem.precision/1.0.0',"
                                    f"'input_ref':{ref_a!r},'params':{{'kind':'mixed_small'}},"
                                    "'result':{'ticks':[10, 10]}}, open(OUTPUT_PATH,'w'))\n"
                                ),
                                "output_filename": "mix_ok.json",
                            },
                            "pt-2a-mix-ok",
                        )
                        self.assertTrue(res_mix_ok["formal_metric_verification"]["verified"])
                    finally:
                        python_transform.unregister_formal_metric_provider("geochem.precision/1.0.0")
                finally:
                    python_transform.unregister_formal_metric_provider("geochem.array_check/1.0.0")

    def test_03_b2_c9_research_topics_multihop_withdrawal_and_narrowing(self) -> None:
        """B2-C9: multi-hop withdrawal, hidden intermediate privacy, zero-message permission narrowing, fixed (C,H,P) pagination, and hard view equation."""
        def _apply_client_entries(client_state: dict[str, dict], entries: list[dict]) -> dict[str, dict]:
            """Independent client-side state reducer: applies delivered page entries purely by hint_id & replaces."""
            state = dict(client_state)
            for entry in entries:
                action = entry.get("action")
                if action in ("withdrawn", "retract"):
                    target = entry.get("replaces")
                    self.assertIn(target, state, f"Orphan withdrawal/retract for unknown {target!r}: {entry}")
                    del state[target]
                else:
                    if entry.get("replaces") in state:
                        del state[entry["replaces"]]
                    state[entry["hint_id"]] = entry
            return state

        # ------------------------------------------------------------------
        # 1) Direct in-memory `_project` falsification (Codex R01 exact probe)
        # ------------------------------------------------------------------
        def _msg(eid: int, hid: str, action: str, *, topic: str = "t1", sender: str = "author",
                 replaces: str | None = None, parents: list[str] | None = None,
                 vis: list[str] | None = None, interp: str | None = None,
                 origins: list[str] | None = None) -> dict:
            m = {
                "event_id": eid, "topic": topic, "hint_id": hid, "action": action,
                "sender_scope": sender, "parent_hint_ids": list(parents or []),
                "origin_hint_id": (origins[0] if origins and len(origins) == 1 else (hid if not origins else None)),
                "origin_hint_ids": list(origins or [hid]),
                "source_refs": list(vis or []), "original_source_refs": list(vis or []),
                "originals": [], "question": None, "interpretation": interp,
                "visibility_refs": list(vis or []), "goal_version": 1,
            }
            if replaces is not None:
                m["replaces"] = replaces
            return m

        # 1a) h1 -> h2 (correct h1) -> h3 (retract h2), reader cursor=1 -> minimal withdrawal of h1!
        msgs_retract = [
            _msg(1, "h1", "publish", interp="v1"),
            _msg(2, "h2", "correct", replaces="h1", parents=["h1"], origins=["h1"], interp="v2"),
            _msg(3, "h3", "retract", replaces="h2", parents=["h2"], origins=["h1"]),
        ]
        delta_ret = research_topics._project(msgs_retract, set(), 1, reader="reader")
        self.assertEqual(delta_ret, [{"event_id": 3, "topic": "t1", "action": "withdrawn", "replaces": "h1"}])
        self.assertEqual(_apply_client_entries({"h1": msgs_retract[0]}, delta_ret), {})
        # Raw event log untouched: h3 still has replaces="h2"
        self.assertEqual(msgs_retract[2]["replaces"], "h2")

        # 1b) h1 -> h2 (correct h1) -> h3 (system withdrawn h2), reader cursor=1 -> minimal withdrawal of h1!
        msgs_sys = [
            _msg(1, "h1", "publish", interp="v1"),
            _msg(2, "h2", "correct", replaces="h1", parents=["h1"], origins=["h1"], interp="v2"),
            _msg(3, "h3", "withdrawn", sender="GX", replaces="h2", parents=["h2"], origins=["h1"]),
        ]
        delta_sys = research_topics._project(msgs_sys, set(), 1, reader="reader")
        self.assertEqual(delta_sys, [{"event_id": 3, "topic": "t1", "action": "withdrawn", "replaces": "h1"}])

        # 1c) h1 (public) -> h2 (PRIVATE, replaces h1) -> h3 (public, replaces h2): atomic replacement, ZERO h2 leak!
        msgs_hidden_mid = [
            _msg(1, "h1", "publish", vis=["pub"], interp="v1"),
            _msg(2, "h2", "correct", replaces="h1", parents=["h1"], origins=["h1"], vis=["pub", "secret"], interp="SECRET TEXT"),
            _msg(3, "h3", "correct", replaces="h2", parents=["h2"], origins=["h1"], vis=["pub"], interp="v3 public"),
        ]
        delta_mid = research_topics._project(msgs_hidden_mid, {"pub"}, 1, reader="reader")
        self.assertEqual(len(delta_mid), 1)
        self.assertEqual(delta_mid[0]["hint_id"], "h3")
        self.assertEqual(delta_mid[0]["replaces"], "h1")
        self.assertEqual(delta_mid[0]["parent_hint_ids"], ["h1"])
        self.assertNotIn("h2", json.dumps(delta_mid))
        self.assertNotIn("SECRET TEXT", json.dumps(delta_mid))
        self.assertEqual(msgs_hidden_mid[2]["replaces"], "h2")  # raw event preserved
        applied_mid = _apply_client_entries({"h1": msgs_hidden_mid[0]}, delta_mid)
        self.assertEqual(set(applied_mid), {"h3"})

        # 1d) Never-visible before C -> ZERO orphan retraction!
        msgs_never_vis = [
            _msg(1, "p1", "publish", vis=["secret"], interp="hidden"),
            _msg(2, "p2", "retract", replaces="p1", parents=["p1"], origins=["p1"], vis=["secret"]),
            _msg(3, "q1", "publish", vis=["pub"], interp="after cursor"),
            _msg(4, "q2", "retract", replaces="q1", parents=["q1"], origins=["q1"], vis=["pub"]),
        ]
        self.assertEqual(research_topics._project(msgs_never_vis, {"pub"}, 1, reader="reader"), [])

        # ------------------------------------------------------------------
        # 2) End-to-end SQLite Study: multi-hop, pure permission narrowing,
        #    fixed (C, H, P) pagination + concurrent post-H writes + cold restart,
        #    sibling independence, mid-batch narrowing, and cross-topic 2-hop withdrawal
        # ------------------------------------------------------------------
        from gx_core.p0 import cli, harness_policy, v62_modules
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "topics_study"
            work.mkdir()
            mat_a = work / "station_a.txt"
            mat_b = work / "station_b.txt"
            mat_a.write_text("Station A reading = 12.4\n", encoding="utf-8")
            mat_b.write_text("Station B reading = 18.9\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "deep",
                    "capabilities": [],
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [
                        {"path": str(mat_a), "role": "material"},
                        {"path": str(mat_b), "role": "material"},
                    ],
                },
            ) as s:
                ref_a, ref_b = s.materials
                seq = [0]

                def _open(name: str, refs: list[str]):
                    args = s.open_args(name, inputs=refs, caps=[], limits={"api_calls": 4, "worker_tasks": 3, "tokens": 4000})
                    args.update(module_id="ad_hoc", expected_delivery="Inspect station readings.")
                    opened = s.call(s.lead, "gx_open_module", args, f"open-{name}")
                    return s.bind(opened["task_id"])

                def _hint(actor, topic: str, action: str, **kwargs):
                    seq[0] += 1
                    key = f"h-{seq[0]}"
                    return s.call(
                        actor,
                        "gx_send_research_hint",
                        {"operation_key": key, "topic": topic, "action": action, **kwargs},
                        key,
                    )

                def _ctx(actor, call_id: str | None = None):
                    if call_id is None:
                        seq[0] += 1
                        call_id = f"ctx-{seq[0]}"
                    return s.call(actor, "gx_task_context", {}, call_id)

                def _mod_row(actor):
                    return s.conn.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND scope=?",
                        (s.run_id, actor.scope),
                    ).fetchone()

                author = _open("author", [ref_a, ref_b])
                reader = _open("reader", [ref_a, ref_b])
                reader_unread = _open("unread", [ref_a, ref_b])
                helper = _open("helper", [ref_a, ref_b])
                leg_unread = _open("leg-unread-mod", [ref_a, ref_b])

                # 2a) Subscribe reader & reader_unread to "narrow-topic"
                _hint(reader, "narrow-topic", "subscribe")
                _hint(reader_unread, "narrow-topic", "subscribe")
                n_msg = _hint(
                    author, "narrow-topic", "publish",
                    interpretation="Private station A anomaly = 99.1",
                    source_refs=[ref_a],
                )
                # reader consumes n_msg (saving call_id for later replay check); reader_unread does NOT!
                r_got = _ctx(reader, "read-n-msg")
                r_page = next(p for p in r_got["research_topics"] if p["topic"] == "narrow-topic")
                self.assertEqual([e["hint_id"] for e in r_page["entries"]], [n_msg["hint_id"]])
                r_narrow_state = _apply_client_entries({}, r_page["entries"])
                self.assertFalse(research_topics.pending(s.conn, _mod_row(reader)))
                self.assertTrue(research_topics.pending(s.conn, _mod_row(reader_unread)))

                # PURE PERMISSION NARROWING with ZERO new topic messages!
                # Drop ref_a from both reader and reader_unread (leaving only {ref_b}).
                max_ev_before_narrow = s.conn.execute(
                    "SELECT coalesce(max(event_id), 0) FROM events WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                orig_visible = research_topics.visible_refs

                def _narrowed_visible(conn, member):
                    if member["scope"] in (reader.scope, reader_unread.scope):
                        return {ref_b}
                    return orig_visible(conn, member)

                with patch.object(research_topics, "visible_refs", side_effect=_narrowed_visible):
                    # Reader who RECEIVED n_msg MUST have pending() == True even with after=max_ev!
                    self.assertTrue(research_topics.pending(s.conn, _mod_row(reader), after=0))
                    self.assertTrue(research_topics.pending(s.conn, _mod_row(reader), after=max_ev_before_narrow))
                    # Unread subscriber who NEVER received n_msg MUST have pending() == False (ZERO notification)!
                    self.assertFalse(research_topics.pending(s.conn, _mod_row(reader_unread), after=0))
                    self.assertFalse(research_topics.pending(s.conn, _mod_row(reader_unread), after=max_ev_before_narrow))

                    # Replaying old content-bearing receipt "read-n-msg" MUST raise ScopeDenied (never leaks old text)!
                    with self.assertRaises(ScopeDenied):
                        _ctx(reader, "read-n-msg")

                    # Reader fetches minimal withdrawal under new call_id
                    w_resp = _ctx(reader, "withdraw-after-narrow")
                    w_page = next(p for p in w_resp["research_topics"] if p["topic"] == "narrow-topic")
                    self.assertEqual(len(w_page["entries"]), 1)
                    w_entry = w_page["entries"][0]
                    self.assertEqual(w_entry["action"], "withdrawn")
                    self.assertEqual(w_entry["replaces"], n_msg["hint_id"])
                    self.assertEqual(set(w_entry), {"event_id", "topic", "action", "replaces"})
                    self.assertNotIn("99.1", json.dumps(w_resp))
                    r_narrow_state = _apply_client_entries(r_narrow_state, w_page["entries"])
                    self.assertEqual(r_narrow_state, {})

                    # Idempotent retry of the minimal withdrawal receipt succeeds without leaking content!
                    self.assertEqual(_ctx(reader, "withdraw-after-narrow"), w_resp)

                    # No further pending wake & empty follow-up read for reader; zero entries for reader_unread!
                    self.assertFalse(research_topics.pending(s.conn, _mod_row(reader), after=0))
                    self.assertEqual(
                        next(p for p in _ctx(reader)["research_topics"] if p["topic"] == "narrow-topic")["entries"],
                        [],
                    )
                    self.assertEqual(
                        next(p for p in _ctx(reader_unread)["research_topics"] if p["topic"] == "narrow-topic")["entries"],
                        [],
                    )

                # 2b) Fixed (C, H, P) pagination + multi-hop retract/replace + sibling branch independence
                #     + concurrent post-H writes + cold SQLite restart + HARD INVARIANT EQUATION!
                _hint(reader, "batch-topic", "subscribe")
                base = _hint(author, "batch-topic", "publish", interpretation="shared base", source_refs=[ref_b])
                h1 = _hint(author, "batch-topic", "publish", interpretation="h1 initial", source_refs=[ref_b])
                k1 = _hint(author, "batch-topic", "publish", interpretation="k1 initial", source_refs=[ref_b])
                # Two independent sibling branches sharing the exact same origin_hint_ids=[base]
                sib1 = _hint(author, "batch-topic", "publish", interpretation="sibling 1 v1", parent_hint_ids=[base["hint_id"]], source_refs=[ref_b])
                sib2 = _hint(helper, "batch-topic", "publish", interpretation="sibling 2 untouched", parent_hint_ids=[base["hint_id"]], source_refs=[ref_b])
                self.assertEqual(sib1["origin_hint_ids"], [base["hint_id"]])
                self.assertEqual(sib2["origin_hint_ids"], [base["hint_id"]])

                # Reader consumes initial baseline -> state(C)
                init_page = next(p for p in _ctx(reader)["research_topics"] if p["topic"] == "batch-topic")
                state_c = _apply_client_entries({}, init_page["entries"])
                self.assertEqual(set(state_c), {base["hint_id"], h1["hint_id"], k1["hint_id"], sib1["hint_id"], sib2["hint_id"]})
                cursor_c = init_page["cursor"]

                # Now accumulate a multi-hop batch (C, H]:
                # - h1 -> h2 (correct) -> h3 (retract)
                h2 = _hint(author, "batch-topic", "correct", parent_hint_ids=[h1["hint_id"]], interpretation="h2 intermediate", source_refs=[ref_b])
                h3 = _hint(author, "batch-topic", "retract", parent_hint_ids=[h2["hint_id"]])
                # - k1 -> k2 (correct) -> k3 (correct)
                k2 = _hint(author, "batch-topic", "correct", parent_hint_ids=[k1["hint_id"]], interpretation="k2 intermediate", source_refs=[ref_b])
                k3 = _hint(author, "batch-topic", "correct", parent_hint_ids=[k2["hint_id"]], interpretation="k3 final", source_refs=[ref_b])
                # - sib1 corrected to sib1_v2 (sib2 MUST stay untouched!)
                sib1_v2 = _hint(author, "batch-topic", "correct", parent_hint_ids=[sib1["hint_id"]], interpretation="sibling 1 v2", source_refs=[ref_b])
                # - new message n1 published
                n1 = _hint(author, "batch-topic", "publish", interpretation="new n1 inside H", source_refs=[ref_b])
                head_h = n1["event_id"]

                # Verify raw SQLite event preserves original h3.replaces == h2 and k3.replaces == k2!
                raw_h3 = json.loads(s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND event_id=?", (s.run_id, h3["event_id"])
                ).fetchone()[0])
                raw_k3 = json.loads(s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND event_id=?", (s.run_id, k3["event_id"])
                ).fetchone()[0])
                self.assertEqual(raw_h3["replaces"], h2["hint_id"])
                self.assertEqual(raw_k3["replaces"], k2["hint_id"])

                # Compute exact ground-truth effective_view(H) for batch-topic!
                all_msgs_at_h = [
                    m for m in research_topics._messages(s.conn, s.run_id, 1)
                    if m["event_id"] <= head_h
                ]
                eff_h_list, _ = research_topics._effective_view(all_msgs_at_h, {ref_a, ref_b}, reader=reader.scope)
                eff_h_ids = {e["hint_id"] for e in eff_h_list if e["topic"] == "batch-topic"}
                self.assertEqual(eff_h_ids, {base["hint_id"], k3["hint_id"], sib1_v2["hint_id"], sib2["hint_id"], n1["hint_id"]})

                # Page through batch (C, H] with PAGE_SIZE=1, injecting post-H writes AFTER Page 1!
                batch1_entries: list[dict] = []
                after_h_pub = None
                after_h_ret_n1 = None
                with patch.object(research_topics, "PAGE_SIZE", 1):
                    for step in range(10):
                        pg = next(p for p in _ctx(reader)["research_topics"] if p["topic"] == "batch-topic")
                        batch1_entries.extend(pg["entries"])
                        if step == 0:
                            # Verify CONSUMED recorded fixed batch window (C, H, P=1)!
                            last_c = json.loads(s.conn.execute(
                                "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=? ORDER BY event_id DESC LIMIT 1",
                                (s.run_id, research_topics.CONSUMED, reader.scope),
                            ).fetchone()[0])
                            self.assertEqual(last_c["batch_start_cursor"], cursor_c)
                            self.assertEqual(last_c["batch_end_cursor"], head_h)
                            self.assertEqual(last_c["batch_page_index"], 1)
                            # Inject concurrent post-H writes while batch (C, H] is mid-flight!
                            after_h_pub = _hint(author, "batch-topic", "publish", interpretation="post-H arrival", source_refs=[ref_b])
                            after_h_ret_n1 = _hint(author, "batch-topic", "retract", parent_hint_ids=[n1["hint_id"]])
                        if pg["cursor"] >= head_h:
                            # Final page of batch (C, H] MUST report has_more=True because post-H writes exist!
                            self.assertEqual(pg["cursor"], head_h)
                            self.assertTrue(pg["has_more"])
                            break
                    else:
                        self.fail("Fixed batch (C, H] did not terminate within 10 pages")

                # Neither h2 nor k2 nor post-H arrivals leaked into batch (C, H]!
                batch1_json = json.dumps(batch1_entries)
                self.assertNotIn(h2["hint_id"], batch1_json)
                self.assertNotIn(k2["hint_id"], batch1_json)
                self.assertNotIn(after_h_pub["hint_id"], batch1_json)
                # HARD EQUATION #1: state(C) + apply(all pages in (C, H]) == effective_view(H)
                state_after_h = _apply_client_entries(state_c, batch1_entries)
                self.assertEqual(set(state_after_h), eff_h_ids)
                # Sibling 2 stayed completely untouched while sibling 1 moved to sib1_v2!
                self.assertEqual(state_after_h[sib2["hint_id"]]["interpretation"], "sibling 2 untouched")
                self.assertEqual(state_after_h[k3["hint_id"]]["replaces"], k1["hint_id"])

                # Cold SQLite restart, then drain batch 2 (H, H2]!
                s.stack.close()
                with ResearchStudy(work, reopen=True) as cold:
                    s_cold = cold
                    for actor in (author, reader, reader_unread, helper, leg_unread):
                        s_cold.roots.active_turns[actor.thread] = actor.turn
                    batch2_entries: list[dict] = []
                    with patch.object(research_topics, "PAGE_SIZE", 1):
                        for _ in range(6):
                            seq[0] += 1
                            pg2 = next(
                                p for p in s_cold.call(reader, "gx_task_context", {}, f"cold-{seq[0]}")["research_topics"]
                                if p["topic"] == "batch-topic"
                            )
                            batch2_entries.extend(pg2["entries"])
                            if not pg2["has_more"]:
                                break
                    head_h2 = after_h_ret_n1["event_id"]
                    all_msgs_h2 = [
                        m for m in research_topics._messages(s_cold.conn, s_cold.run_id, 1)
                        if m["event_id"] <= head_h2
                    ]
                    eff_h2_list, _ = research_topics._effective_view(all_msgs_h2, {ref_a, ref_b}, reader=reader.scope)
                    eff_h2_ids = {e["hint_id"] for e in eff_h2_list if e["topic"] == "batch-topic"}
                    # HARD EQUATION #2 after cold restart:
                    state_after_h2 = _apply_client_entries(state_after_h, batch2_entries)
                    self.assertEqual(set(state_after_h2), eff_h2_ids)
                    self.assertIn(after_h_pub["hint_id"], state_after_h2)
                    self.assertNotIn(n1["hint_id"], state_after_h2)

                    # 2c) Cross-topic 2-hop dependent withdrawal (`x1` in alpha <- `d1` -> `d2` in beta, reader holds `d1`,
                    #     then `x1` retracted in alpha -> reader's beta page withdraws `d1` without leaking `d2`!)
                    def _cold_hint(actor, topic: str, action: str, **kwargs):
                        seq[0] += 1
                        key = f"ch-{seq[0]}"
                        return s_cold.call(
                            actor, "gx_send_research_hint",
                            {"operation_key": key, "topic": topic, "action": action, **kwargs}, key,
                        )

                    _cold_hint(reader, "beta-dep", "subscribe")
                    x1 = _cold_hint(author, "alpha-src", "publish", interpretation="upstream alpha", source_refs=[ref_b])
                    d1 = _cold_hint(helper, "beta-dep", "publish", interpretation="beta dep v1", parent_hint_ids=[x1["hint_id"]], source_refs=[ref_b])
                    seq[0] += 1
                    beta_init = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"beta-init-{seq[0]}")["research_topics"]
                        if p["topic"] == "beta-dep"
                    )
                    beta_state = _apply_client_entries({}, beta_init["entries"])
                    self.assertEqual(set(beta_state), {d1["hint_id"]})
                    # helper revises d1 -> d2 in beta-dep (reader does not read yet), then author retracts x1 in alpha-src!
                    d2 = _cold_hint(helper, "beta-dep", "correct", parent_hint_ids=[d1["hint_id"]], interpretation="beta dep v2", source_refs=[ref_b])
                    _cold_hint(author, "alpha-src", "retract", parent_hint_ids=[x1["hint_id"]])
                    seq[0] += 1
                    beta_after = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"beta-after-{seq[0]}")["research_topics"]
                        if p["topic"] == "beta-dep"
                    )
                    self.assertEqual(len(beta_after["entries"]), 1)
                    self.assertEqual(beta_after["entries"][0]["action"], "withdrawn")
                    self.assertEqual(beta_after["entries"][0]["replaces"], d1["hint_id"])
                    self.assertNotIn(d2["hint_id"], json.dumps(beta_after))
                    self.assertEqual(_apply_client_entries(beta_state, beta_after["entries"]), {})

                    # 2d) Mid-batch permission narrowing (Page 1 delivers ref_a item; before Page 2 ref_a is revoked;
                    #     Page 2+ delivers remaining public item AND withdraws the Page 1 ref_a item!)
                    _cold_hint(reader, "mid-narrow", "subscribe")
                    m_priv = _cold_hint(author, "mid-narrow", "publish", interpretation="needs ref_a", source_refs=[ref_a])
                    m_pub = _cold_hint(author, "mid-narrow", "publish", interpretation="needs ref_b", source_refs=[ref_b])
                    mid_state: dict[str, dict] = {}
                    with patch.object(research_topics, "PAGE_SIZE", 1):
                        seq[0] += 1
                        p1 = next(
                            p for p in s_cold.call(reader, "gx_task_context", {}, f"mid-p1-{seq[0]}")["research_topics"]
                            if p["topic"] == "mid-narrow"
                        )
                        self.assertEqual([e["hint_id"] for e in p1["entries"]], [m_priv["hint_id"]])
                        self.assertTrue(p1["has_more"])
                        mid_state = _apply_client_entries(mid_state, p1["entries"])
                        with patch.object(research_topics, "visible_refs", side_effect=_narrowed_visible):
                            for _ in range(4):
                                seq[0] += 1
                                pk = next(
                                    p for p in s_cold.call(reader, "gx_task_context", {}, f"mid-pk-{seq[0]}")["research_topics"]
                                    if p["topic"] == "mid-narrow"
                                )
                                mid_state = _apply_client_entries(mid_state, pk["entries"])
                                if not pk["has_more"]:
                                    break
                    self.assertEqual(set(mid_state), {m_pub["hint_id"]})

                    # 2e) _wake & notice_due coalescing across multi-hop h1 -> h2 -> h3(retract)
                    _cold_hint(reader, "wake-mh", "subscribe")
                    w1 = _cold_hint(author, "wake-mh", "publish", interpretation="wake v1", source_refs=[ref_b])
                    seq[0] += 1
                    w_init = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"wake-init-{seq[0]}")["research_topics"]
                        if p["topic"] == "wake-mh"
                    )
                    self.assertEqual([e["hint_id"] for e in w_init["entries"]], [w1["hint_id"]])
                    w2 = _cold_hint(author, "wake-mh", "correct", parent_hint_ids=[w1["hint_id"]], interpretation="wake v2", source_refs=[ref_b])
                    w3 = _cold_hint(author, "wake-mh", "retract", parent_hint_ids=[w2["hint_id"]])
                    outbox_rows = [
                        json.loads(r[0])
                        for r in s_cold.conn.execute(
                            "SELECT payload_json FROM outbox WHERE topic=? AND json_extract(payload_json,'$.scope')=? ORDER BY rowid",
                            (research_topics.NOTICE, reader.scope),
                        ).fetchall()
                    ]
                    w2_notices = [p for p in outbox_rows if p["event_id"] == w2["event_id"]]
                    w3_notices = [p for p in outbox_rows if p["event_id"] == w3["event_id"]]
                    self.assertTrue(w2_notices and w3_notices, "Expected wake notices enqueued for w2 and w3")
                    # w2 notice MUST be superseded (notice_due == False), while w3 notice MUST be due (True)!
                    self.assertFalse(research_topics.notice_due(s_cold.conn, w2_notices[-1]))
                    self.assertTrue(research_topics.notice_due(s_cold.conn, w3_notices[-1]))
                    # And after reader consumes the minimal withdrawal of w1, w3 notice becomes False too!
                    seq[0] += 1
                    w_done = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"wake-done-{seq[0]}")["research_topics"]
                        if p["topic"] == "wake-mh"
                    )
                    self.assertEqual(w_done["entries"], [{"event_id": w3["event_id"], "topic": "wake-mh", "action": "withdrawn", "replaces": w1["hint_id"]}])
                    self.assertFalse(research_topics.notice_due(s_cold.conn, w3_notices[-1]))

                    # 2f) Codex R01 #2a: unrelated private write in unsubscribed topic U MUST NOT cancel
                    #     a valid public wake notice in subscribed topic T when permission narrows!
                    _cold_hint(reader, "t-public", "subscribe")
                    a_priv = _cold_hint(author, "t-public", "publish", interpretation="needs ref_a in T", source_refs=[ref_a])
                    seq[0] += 1
                    t_init = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"t-init-{seq[0]}")["research_topics"]
                        if p["topic"] == "t-public"
                    )
                    self.assertEqual([e["hint_id"] for e in t_init["entries"]], [a_priv["hint_id"]])
                    b_pub = _cold_hint(author, "t-public", "publish", interpretation="public b in T", source_refs=[ref_b])
                    b_notices = [
                        json.loads(r[0])
                        for r in s_cold.conn.execute(
                            "SELECT payload_json FROM outbox WHERE topic=? AND consumed_at IS NULL AND json_extract(payload_json,'$.scope')=? AND json_extract(payload_json,'$.event_id')=?",
                            (research_topics.NOTICE, reader.scope, b_pub["event_id"]),
                        ).fetchall()
                    ]
                    self.assertTrue(b_notices, "Expected wake notice for b_pub in T")
                    b_notice = b_notices[-1]
                    reader_row = s_cold.conn.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND scope=?", (s_cold.run_id, reader.scope)
                    ).fetchone()
                    with patch.object(research_topics, "visible_refs", side_effect=_narrowed_visible):
                        self.assertTrue(research_topics.pending(s_cold.conn, reader_row, after=0))
                        self.assertTrue(research_topics.notice_due(s_cold.conn, b_notice))
                        # Write an unrelated PRIVATE message into unsubscribed topic U!
                        _cold_hint(author, "u-unsubscribed", "publish", interpretation="private U noise", source_refs=[ref_a])
                        # Pending AND notice_due(b_pub) MUST remain True!
                        self.assertTrue(research_topics.pending(s_cold.conn, reader_row, after=0))
                        self.assertTrue(research_topics.notice_due(s_cold.conn, b_notice))
                        seq[0] += 1
                        t_after = next(
                            p for p in s_cold.call(reader, "gx_task_context", {}, f"t-after-{seq[0]}")["research_topics"]
                            if p["topic"] == "t-public"
                        )
                        self.assertEqual(
                            {(e["action"], e.get("hint_id") or e.get("replaces")) for e in t_after["entries"]},
                            {("withdrawn", a_priv["hint_id"]), ("publish", b_pub["hint_id"])},
                        )
                        self.assertFalse(research_topics.pending(s_cold.conn, reader_row, after=0))
                        self.assertFalse(research_topics.notice_due(s_cold.conn, b_notice))

                    # 2g) Codex R01 #2b: unfinished fixed batch H (17 msgs, PAGE_SIZE=16, #17 retracted after H)
                    #     keeps pending(), _page(), and has_more 100% consistent!
                    _cold_hint(reader, "batch-17", "subscribe")
                    msgs_17 = [
                        _cold_hint(author, "batch-17", "publish", interpretation=f"item {i}", source_refs=[ref_b])
                        for i in range(17)
                    ]
                    seq[0] += 1
                    p17_1 = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"b17-p1-{seq[0]}")["research_topics"]
                        if p["topic"] == "batch-17"
                    )
                    self.assertEqual(len(p17_1["entries"]), 16)
                    self.assertTrue(p17_1["has_more"])
                    # Retract #17 AFTER batch H was pinned by Page 1!
                    _cold_hint(author, "batch-17", "retract", parent_hint_ids=[msgs_17[16]["hint_id"]])
                    # pending(after=0) MUST stay True while batch H still has #17 undelivered!
                    self.assertTrue(research_topics.pending(s_cold.conn, reader_row, after=0))
                    seq[0] += 1
                    p17_2 = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"b17-p2-{seq[0]}")["research_topics"]
                        if p["topic"] == "batch-17"
                    )
                    self.assertEqual([e["hint_id"] for e in p17_2["entries"]], [msgs_17[16]["hint_id"]])
                    self.assertTrue(p17_2["has_more"])
                    self.assertTrue(research_topics.pending(s_cold.conn, reader_row, after=0))
                    seq[0] += 1
                    p17_3 = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"b17-p3-{seq[0]}")["research_topics"]
                        if p["topic"] == "batch-17"
                    )
                    self.assertEqual(len(p17_3["entries"]), 1)
                    self.assertEqual(p17_3["entries"][0]["action"], "retract")
                    self.assertEqual(p17_3["entries"][0]["replaces"], msgs_17[16]["hint_id"])
                    self.assertFalse(p17_3["has_more"])
                    self.assertFalse(research_topics.pending(s_cold.conn, reader_row, after=0))

                    # 2h) Codex R01 #2c: legacy 5729af74 CONSUMED (no active_hint_ids) recovery from committed
                    #     receipts (read + revoke A; unread + gain A + retract) AND unproven bare legacy fallback!
                    #     2h-i: Legacy reader WITH committed receipt that delivered leg_h1, upgraded, then A revoked
                    _cold_hint(reader, "legacy-read", "subscribe")
                    leg_h1 = _cold_hint(author, "legacy-read", "publish", interpretation="legacy secret h1", source_refs=[ref_a])
                    seq[0] += 1
                    leg_read_call = f"leg-read-{seq[0]}"
                    leg_p = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, leg_read_call)["research_topics"]
                        if p["topic"] == "legacy-read"
                    )
                    self.assertEqual([e["hint_id"] for e in leg_p["entries"]], [leg_h1["hint_id"]])
                    # Downgrade CONSUMED events on legacy-read to 5729af74 shape (topic + cursor ONLY)
                    with store.transaction(s_cold.conn, transaction_owner="test", operation="sim_legacy_consumed", run_id=s_cold.run_id) as tx:
                        for row in tx.execute(
                            "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=? AND json_extract(payload_json,'$.topic')=?",
                            (s_cold.run_id, research_topics.CONSUMED, reader.scope, "legacy-read"),
                        ).fetchall():
                            pl = json.loads(row["payload_json"])
                            legacy_pl = {"goal_version": pl["goal_version"], "topic": pl["topic"], "cursor": pl["cursor"]}
                            tx.execute("UPDATE events SET payload_json=? WHERE event_id=?", (json.dumps(legacy_pl), row["event_id"]))
                    with patch.object(research_topics, "visible_refs", side_effect=_narrowed_visible):
                        # Must recover leg_h1 from committed p0_root_calls receipt -> pending=True & withdraw!
                        self.assertTrue(research_topics.pending(s_cold.conn, reader_row, after=0))
                        with self.assertRaises(ScopeDenied):
                            s_cold.call(reader, "gx_task_context", {}, leg_read_call)
                        seq[0] += 1
                        leg_w_call = f"leg-withdraw-{seq[0]}"
                        leg_w_resp = s_cold.call(reader, "gx_task_context", {}, leg_w_call)
                        leg_w_pg = next(p for p in leg_w_resp["research_topics"] if p["topic"] == "legacy-read")
                        self.assertEqual(len(leg_w_pg["entries"]), 1)
                        self.assertEqual(leg_w_pg["entries"][0]["action"], "withdrawn")
                        self.assertEqual(leg_w_pg["entries"][0]["replaces"], leg_h1["hint_id"])
                        self.assertEqual(s_cold.call(reader, "gx_task_context", {}, leg_w_call), leg_w_resp)
                        self.assertFalse(research_topics.pending(s_cold.conn, reader_row, after=0))

                    #     2h-ii: Reverse legacy case — dedicated fresh reader had NO A when cursor passed leg_h2
                    #            (empty committed receipt), upgraded, then gained A after author retracted leg_h2
                    #            -> ZERO pending wake and ZERO orphan withdrawal!
                    unread_row = s_cold.conn.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND scope=?", (s_cold.run_id, leg_unread.scope)
                    ).fetchone()

                    def _narrow_leg_unread(conn, member):
                        if member["scope"] == leg_unread.scope:
                            return {ref_b}
                        return orig_visible(conn, member)

                    with patch.object(research_topics, "visible_refs", side_effect=_narrow_leg_unread):
                        _cold_hint(leg_unread, "legacy-unread", "subscribe")
                        leg_h2 = _cold_hint(author, "legacy-unread", "publish", interpretation="invisible to unread", source_refs=[ref_a])
                        seq[0] += 1
                        lu_pg = next(
                            p for p in s_cold.call(leg_unread, "gx_task_context", {}, f"lu-empty-{seq[0]}")["research_topics"]
                            if p["topic"] == "legacy-unread"
                        )
                        self.assertEqual(lu_pg["entries"], [])
                    # Downgrade CONSUMED for legacy-unread to 5729af74 shape
                    with store.transaction(s_cold.conn, transaction_owner="test", operation="sim_legacy_unread", run_id=s_cold.run_id) as tx:
                        for row in tx.execute(
                            "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=? AND json_extract(payload_json,'$.topic')=?",
                            (s_cold.run_id, research_topics.CONSUMED, leg_unread.scope, "legacy-unread"),
                        ).fetchall():
                            pl = json.loads(row["payload_json"])
                            legacy_pl = {"goal_version": pl["goal_version"], "topic": pl["topic"], "cursor": pl["cursor"]}
                            tx.execute("UPDATE events SET payload_json=? WHERE event_id=?", (json.dumps(legacy_pl), row["event_id"]))
                    # Now leg_unread HAS ref_a (default grant) AND author retracts leg_h2 before reader reads!
                    _cold_hint(author, "legacy-unread", "retract", parent_hint_ids=[leg_h2["hint_id"]])
                    self.assertFalse(research_topics.pending(s_cold.conn, unread_row, after=0))
                    seq[0] += 1
                    lu_after = next(
                        p for p in s_cold.call(leg_unread, "gx_task_context", {}, f"lu-after-{seq[0]}")["research_topics"]
                        if p["topic"] == "legacy-unread"
                    )
                    self.assertEqual(lu_after["entries"], [])

                    #     2h-iii: Bare unproven legacy CONSUMED (ZERO p0_root_calls receipts): never guesses private IDs!
                    #     (a) Gain A + retract bare_priv -> ZERO orphan withdrawal!
                    bare_priv = _cold_hint(author, "legacy-bare", "publish", interpretation="bare private", source_refs=[ref_a])
                    with store.transaction(s_cold.conn, transaction_owner="test", operation="sim_bare_legacy", run_id=s_cold.run_id) as tx:
                        research_topics._append(tx, "GX", unread_row, research_topics.SUBSCRIBE, unread_row["scope"], {"topic": "legacy-bare", "high_water": bare_priv["event_id"]})
                        research_topics._append(tx, "GX", unread_row, research_topics.CONSUMED, unread_row["scope"], {"topic": "legacy-bare", "cursor": bare_priv["event_id"]})
                    _cold_hint(author, "legacy-bare", "retract", parent_hint_ids=[bare_priv["hint_id"]])
                    seq[0] += 1
                    bare_pg = next(
                        p for p in s_cold.call(leg_unread, "gx_task_context", {}, f"bare-after-{seq[0]}")["research_topics"]
                        if p["topic"] == "legacy-bare"
                    )
                    self.assertEqual(bare_pg["entries"], [])
                    self.assertFalse(research_topics.pending(s_cold.conn, unread_row, after=0))

                    #     (b) Bare unproven legacy CONSUMED + revoke A -> asks for one topic refresh without guessing
                    #         any private hint_id, then settles pending=False!
                    bare_priv2 = _cold_hint(author, "legacy-bare-revoke", "publish", interpretation="bare private 2", source_refs=[ref_a])
                    with store.transaction(s_cold.conn, transaction_owner="test", operation="sim_bare_legacy_2", run_id=s_cold.run_id) as tx:
                        research_topics._append(tx, "GX", unread_row, research_topics.SUBSCRIBE, unread_row["scope"], {"topic": "legacy-bare-revoke", "high_water": bare_priv2["event_id"]})
                        research_topics._append(tx, "GX", unread_row, research_topics.CONSUMED, unread_row["scope"], {"topic": "legacy-bare-revoke", "cursor": bare_priv2["event_id"]})
                    with patch.object(research_topics, "visible_refs", side_effect=_narrow_leg_unread):
                        self.assertTrue(research_topics.pending(s_cold.conn, unread_row, after=0))
                        seq[0] += 1
                        bare_pg2 = next(
                            p for p in s_cold.call(leg_unread, "gx_task_context", {}, f"bare-rev-{seq[0]}")["research_topics"]
                            if p["topic"] == "legacy-bare-revoke"
                        )
                        self.assertEqual(bare_pg2["entries"], [])
                        self.assertNotIn(bare_priv2["hint_id"], json.dumps(bare_pg2))
                        self.assertFalse(research_topics.pending(s_cold.conn, unread_row, after=0))

                    # 2i) Codex R02 #4: Driver snapshot + post-H publish + retract race MUST NOT drop in-flight wake!
                    #     1. Empty subscribe -> publish 17 -> read Page 1 (16 items, H=m17, #17 unread, notice 19 pending).
                    #     2. Driver snapshots pending outbox rows BEFORE x@21 arrives.
                    #     3. x@21 arrives -> notice 19 yields to pending notice 21 -> driver completes 19 (0 deliveries).
                    #     4. Before next poll, unread x@21 is retracted!
                    #     5. Next poll processes notice 21 -> re-checks live unread state -> #17 still unread ->
                    #        delivers EXACTLY 1 wake! After Page 2 consumes #17 -> 0 further wakes!
                    _cold_hint(reader, "race-17", "subscribe")
                    race_msgs = [
                        _cold_hint(author, "race-17", "publish", interpretation=f"race {i}", source_refs=[ref_b])
                        for i in range(17)
                    ]
                    # Clear earlier unrelated outbox rows for reader so we observe ONLY this race's exact delivery count.
                    with store.transaction(s_cold.conn, transaction_owner="test", operation="clear_prior_notices", run_id=s_cold.run_id) as tx:
                        tx.execute(
                            "UPDATE outbox SET consumed_at='2026-01-01T00:00:00Z', consumer='test' "
                            "WHERE topic=? AND consumed_at IS NULL AND json_extract(payload_json,'$.scope')=? "
                            "AND json_extract(payload_json,'$.event_id') < ?",
                            (research_topics.NOTICE, reader.scope, race_msgs[16]["event_id"]),
                        )
                    seq[0] += 1
                    r17_p1 = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"r17-p1-{seq[0]}")["research_topics"]
                        if p["topic"] == "race-17"
                    )
                    self.assertEqual(len(r17_p1["entries"]), 16)
                    self.assertTrue(r17_p1["has_more"])
                    # Step 1: Driver snapshots pending outbox rows containing notice for #17!
                    snap_pass1 = s_cold.conn.execute(
                        "SELECT outbox_id, payload_json FROM outbox WHERE topic=? AND consumed_at IS NULL "
                        "AND json_extract(payload_json,'$.scope')=? ORDER BY outbox_id",
                        (research_topics.NOTICE, reader.scope),
                    ).fetchall()
                    self.assertEqual(len(snap_pass1), 1)
                    # Step 2: Before notice_due(19) runs, independent x@21 is published in race-17!
                    x_post = _cold_hint(author, "race-17", "publish", interpretation="post-H x", source_refs=[ref_b])
                    delivered_count = 0
                    # Step 3: Driver runs pass 1 on snap_pass1 (only row 19)
                    for row in snap_pass1:
                        pl = json.loads(row["payload_json"])
                        if research_topics.notice_due(s_cold.conn, pl):
                            delivered_count += 1
                        with store.transaction(s_cold.conn, transaction_owner="test", operation="complete_pass1", run_id=s_cold.run_id) as tx:
                            store.complete_outbox(tx, row["outbox_id"], "test-driver")
                    # Step 4: Before pass 2 runs, unread x_post is RETRACTED!
                    _cold_hint(author, "race-17", "retract", parent_hint_ids=[x_post["hint_id"]])
                    # Step 5: Driver runs pass 2 on remaining pending outbox rows!
                    snap_pass2 = s_cold.conn.execute(
                        "SELECT outbox_id, payload_json FROM outbox WHERE topic=? AND consumed_at IS NULL "
                        "AND json_extract(payload_json,'$.scope')=? ORDER BY outbox_id",
                        (research_topics.NOTICE, reader.scope),
                    ).fetchall()
                    self.assertTrue(snap_pass2, "Successor outbox notice must still be pending for pass 2")
                    for row in snap_pass2:
                        pl = json.loads(row["payload_json"])
                        if research_topics.notice_due(s_cold.conn, pl):
                            delivered_count += 1
                        with store.transaction(s_cold.conn, transaction_owner="test", operation="complete_pass2", run_id=s_cold.run_id) as tx:
                            store.complete_outbox(tx, row["outbox_id"], "test-driver")
                    self.assertEqual(delivered_count, 1, f"Expected exactly 1 coalesced wake for unread #17, got {delivered_count}")
                    # Step 6: Reader drains Page 2 (#17), batch closes, no more unread and no further wakes!
                    seq[0] += 1
                    r17_p2 = next(
                        p for p in s_cold.call(reader, "gx_task_context", {}, f"r17-p2-{seq[0]}")["research_topics"]
                        if p["topic"] == "race-17"
                    )
                    self.assertEqual([e["hint_id"] for e in r17_p2["entries"]], [race_msgs[16]["hint_id"]])
                    self.assertFalse(r17_p2["has_more"])
                    self.assertFalse(research_topics.pending(s_cold.conn, reader_row, after=0))
                    self.assertFalse(research_topics.notice_due(s_cold.conn, json.loads(snap_pass2[-1]["payload_json"])))


if __name__ == "__main__":
    unittest.main()
