"""Tests for eval-macrocycle-interface-developability@5 (org.gx.eval-cards.macrocycle@1.6.0) and @1/@2/@4 retirement."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gx_core.p0 import capability_views, catalog_index, consumption_gate, version_routing
from gx_core.plugins import goal
from gx_core.plugins.catalog import Catalog
from tests.frozen_method_fixture import frozen_options

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
EC4_V5_DIR = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.6.0"
EC4_V5_SCRIPT = EC4_V5_DIR / "job-scripts/eval_macrocycle_interface_developability_v5.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestEC4V5InterfaceDevelopability(unittest.TestCase):
    def test_01_plugin_registered_verified_and_old_versions_retired_from_new_grants(self) -> None:
        cat = Catalog.current(include_archived=True)
        pkg_v5 = cat.verified(("org.gx.eval-cards.macrocycle", "1.6.0"))
        self.assertEqual(pkg_v5.manifest.version, "1.6.0")
        self.assertFalse(cat.method_archived(("org.gx.eval-cards.macrocycle", "1.6.0"), "eval-macrocycle-interface-developability@5"))
        # Old versions remain archived and restorable by frozen digest, never granted to fresh scopes.
        self.assertTrue(cat.method_archived(("org.gx.eval-cards.macrocycle", "1.4.1"), "eval-macrocycle-interface-developability@4"))
        self.assertTrue(cat.method_archived(("org.gx.eval-cards.macrocycle", "1.1.0"), "eval-macrocycle-interface-developability@2"))
        self.assertTrue(cat.method_archived(("org.gx.eval-cards.macrocycle", "1.0.0"), "eval-macrocycle-interface-developability@1"))

        scope = capability_views.freeze_scope({"capability_collections": ["macrocycle_design"]})
        granted = {row["method"] for row in scope["capability_options"]}
        self.assertIn("eval-macrocycle-interface-developability@5", granted)
        for old in ("@1", "@2", "@3", "@4"):
            self.assertNotIn(f"eval-macrocycle-interface-developability{old}", granted)

        # Frozen historical runs still restore @4 cleanly via its exact saved digest.
        saved_v4, = frozen_options("eval-macrocycle-interface-developability@4")
        restored = goal._discover(
            ["eval-macrocycle-interface-developability@4"],
            [saved_v4["provider"]],
            required_providers={"eval-macrocycle-interface-developability@4": saved_v4["provider_digest"]},
        )
        self.assertEqual(restored["eval-macrocycle-interface-developability@4"][0].pin.digest, saved_v4["provider_digest"])

        # Version routing & consumption gate point to @5 under both default (flag OFF) and formal routing.
        decl = version_routing.family_declaration("eval-macrocycle-interface-developability")
        self.assertEqual(decl["verified_default"], "eval-macrocycle-interface-developability@5")
        self.assertEqual(
            decl["ordered_fallbacks"],
            (
                "eval-macrocycle-interface-developability@4",
                "eval-macrocycle-interface-developability@3",
                "eval-macrocycle-interface-developability@2",
            ),
        )
        fresh_scope = {"enabled": set(), "selectable": granted, "disabled": set(), "is_banned": lambda _: False}
        for formal in (False, True):
            resolved, _, refusal, _ = version_routing.resolve_with_receipt(
                "eval-macrocycle-interface-developability",
                fresh_scope,
                flag_overrides={"enable_formal_version_routing": formal},
            )
            self.assertEqual(resolved, "eval-macrocycle-interface-developability@5")
            self.assertIsNone(refusal)
        self.assertIn("eval-macrocycle-interface-developability@5", consumption_gate.VERSIONED_PORT_METADATA)
        self.assertEqual(
            consumption_gate.VERSIONED_PORT_METADATA["eval-macrocycle-interface-developability@5"]["default_purpose"],
            consumption_gate.PURPOSE_RAW_COVALENT,
        )

    def test_02_catalog_taxonomy_and_goal_binding_parameters(self) -> None:
        by_cap = {m["capability_version"]: m for m in catalog_index.installed_methods(registered_only=True)}
        card = by_cap["eval-macrocycle-interface-developability@5"]
        self.assertEqual(card["provider"], "org.gx.eval-cards.macrocycle@1.6.0")
        self.assertIn("evaluation", card["views"])
        self.assertEqual(card["selection_weight"], 93)
        self.assertEqual(card["selection_tier"], "primary_eval_card")
        self.assertIn("cyclic_peptide", card["object_tags"])
        self.assertEqual(card["eval_card"]["id"], "eval-macrocycle-interface-developability@5")

        plugin_mod = _load_module("ec4_v5_plugin_ut", EC4_V5_DIR / "plugin.py")
        bound_inputs, bound_params = plugin_mod.bind(None, "eval-macrocycle-interface-developability@5", ["s1", "t1"], {})
        self.assertEqual(bound_inputs, {"structure": "s1", "target_spec": "t1"})
        self.assertEqual(bound_params["relax_repeats"], 1)
        self.assertEqual(bound_params["seed"], 42)
        self.assertEqual(bound_params["max_ddg_reu"], -15.0)
        with self.assertRaises(ValueError):
            plugin_mod._parameters({"relax_repeats": 0})
        with self.assertRaises(ValueError):
            plugin_mod._parameters({"seed": -1})
        with self.assertRaises(ValueError):
            plugin_mod._parameters({"unknown_flag": 1})

    def test_03_deterministic_gate_and_dalphaball_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            tspec = work / "target-spec.json"
            tspec.write_text(json.dumps({
                "schema": "gx.target_spec/2",
                "target_id": "9HGD_A",
                "screening": {"decision": "permitted"},
                "design_constraints": {"chemistry": "head_to_tail_amide"},
            }), encoding="utf-8")
            dummy_cif = work / "dummy.cif"
            dummy_cif.write_text("data_test\n#\n", encoding="utf-8")

            # Passing complex override
            m_pass = work / "pass.json"
            m_pass.write_text(json.dumps({
                "mode": "complex",
                "cyclized_in_pyrosetta": True,
                "binder_sap": 14.13,
                "ddg_reu": -50.41,
                "dsasa_a2": 1379.1,
                "shape_complementarity_sc": 0.781,
                "buried_unsat_hbonds": 0,
            }), encoding="utf-8")
            out_pass = work / "out_pass"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V5_SCRIPT),
                    "--structure", str(dummy_cif),
                    "--target-spec", str(tspec),
                    "--metrics-override-json", str(m_pass),
                    "--out", str(out_pass),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rep = json.loads((out_pass / "developability-report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["schema"], "gx.eval_card_developability/2")
            self.assertEqual(rep["capability"], "eval-macrocycle-interface-developability@5")
            self.assertEqual((rep["disposition"], rep["interface_passed"], rep["passed"]), ("PASS", 1, 1))

            # Monomer mode NEVER passes interface gate
            m_mono = work / "mono.json"
            m_mono.write_text(json.dumps({
                "mode": "monomer",
                "cyclized_in_pyrosetta": True,
                "binder_sap": 12.0,
            }), encoding="utf-8")
            out_mono = work / "out_mono"
            proc_m = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V5_SCRIPT),
                    "--structure", str(dummy_cif),
                    "--target-spec", str(tspec),
                    "--metrics-override-json", str(m_mono),
                    "--out", str(out_mono),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc_m.returncode, 0, proc_m.stderr)
            rep_m = json.loads((out_mono / "developability-report.json").read_text(encoding="utf-8"))
            self.assertEqual((rep_m["disposition"], rep_m["interface_passed"], rep_m["passed"]), ("MONOMER_DEVELOPABILITY_ONLY", 0, 0))

            # Missing DAlphaBall fails closed up front instead of letting Rosetta underflow
            proc_fail = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V5_SCRIPT),
                    "--structure", str(dummy_cif),
                    "--target-spec", str(tspec),
                    "--bindcraft", str(work / "missing_bindcraft"),
                    "--library-path", str(work / "missing_lib"),
                    "--out", str(work / "out_fail"),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(proc_fail.returncode, 0)
            self.assertIn("DAlphaBall.gcc", proc_fail.stderr)

    def test_04_cli_plugin_verify_passes_for_1_6_0(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "verify", "org.gx.eval-cards.macrocycle@1.6.0"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
