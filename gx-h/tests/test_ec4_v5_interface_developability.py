"""Tests for eval-macrocycle-interface-developability@6 (org.gx.eval-cards.macrocycle@1.6.1) and @1..@5 retirement."""
from __future__ import annotations

from contextlib import closing
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from acceptance.v622.test_close import close_decision
from gx_core.domain import ids as gx_ids
from gx_core.p0 import (
    capability_views,
    catalog_index,
    consumption_gate,
    research_report,
    v6_goal,
    v6_jobs,
    v62_outputs,
    v623_endpoint_use,
    version_routing,
)
from gx_core.persistence import store
from gx_core.plugins import goal
from gx_core.plugins.catalog import Catalog
from tests.frozen_method_fixture import frozen_options
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests.test_phase1_commit1c import _open_temp_db, _publish_file, _seed_job_for_settle, _seed_run

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
EC4_V6_DIR = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.6.1"
EC4_V6_SCRIPT = EC4_V6_DIR / "job-scripts/eval_macrocycle_interface_developability_v6.py"
EC4_V6_MANIFEST_PATH = EC4_V6_DIR / "methods/eval-macrocycle-interface-developability.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestEC4V6InterfaceDevelopability(unittest.TestCase):
    def test_01_plugin_registered_verified_signed_handoff_and_old_versions_retired(self) -> None:
        cat = Catalog.current(include_archived=True)
        pkg_v7 = cat.verified(("org.gx.eval-cards.macrocycle-rosetta", "1.0.0"))
        self.assertEqual(pkg_v7.manifest.version, "1.0.0")
        self.assertFalse(cat.method_archived(("org.gx.eval-cards.macrocycle-rosetta", "1.0.0"), "eval-macrocycle-interface-developability@7"))
        # Prior releases remain archived and restorable by frozen digest, never granted to fresh scopes.
        for pkg_ver, cap_ver in (("1.6.1", "@6"), ("1.6.0", "@5"), ("1.4.1", "@4"), ("1.1.0", "@2"), ("1.0.0", "@1")):
            self.assertTrue(
                cat.method_archived(("org.gx.eval-cards.macrocycle", pkg_ver), f"eval-macrocycle-interface-developability{cap_ver}")
            )

        scope = capability_views.freeze_scope({"capability_collections": ["macrocycle_design"]})
        granted = {row["method"] for row in scope["capability_options"]}
        self.assertIn("eval-macrocycle-interface-developability@7", granted)
        for old in ("@1", "@2", "@3", "@4", "@5", "@6"):
            self.assertNotIn(f"eval-macrocycle-interface-developability{old}", granted)

        # Frozen historical runs still restore @6, @5 and @4 cleanly via their exact saved digests.
        for archived_ref in ("eval-macrocycle-interface-developability@6", "eval-macrocycle-interface-developability@5", "eval-macrocycle-interface-developability@4"):
            saved, = frozen_options(archived_ref)
            restored = goal._discover(
                [archived_ref],
                [saved["provider"]],
                required_providers={archived_ref: saved["provider_digest"]},
            )
            self.assertEqual(restored[archived_ref][0].pin.digest, saved["provider_digest"])

        # Version routing points to @8 under both default (flag OFF) and formal routing (while @7 stays installed).
        decl = version_routing.family_declaration("eval-macrocycle-interface-developability")
        self.assertEqual(decl["verified_default"], "eval-macrocycle-interface-developability@8")
        self.assertEqual(
            decl["ordered_fallbacks"],
            (
                "eval-macrocycle-interface-developability@7",
                "eval-macrocycle-interface-developability@6",
                "eval-macrocycle-interface-developability@5",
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
            self.assertEqual(resolved, "eval-macrocycle-interface-developability@8")
            self.assertIsNone(refusal)

        # @6 uses signed gx.science_handoff/1 port_purposes — NO hardcoded row needed in VERSIONED_PORT_METADATA!
        self.assertNotIn("eval-macrocycle-interface-developability@6", consumption_gate.VERSIONED_PORT_METADATA)
        manifest_doc = json.loads(EC4_V6_MANIFEST_PATH.read_text(encoding="utf-8"))["manifest"]
        self.assertEqual(
            consumption_gate.resolve_port_purpose(
                "eval-macrocycle-interface-developability@6",
                port_role="structure",
                manifest_doc=manifest_doc,
            ),
            (consumption_gate.PURPOSE_RAW_COVALENT, True),
        )
        self.assertEqual(
            consumption_gate.resolve_port_purpose(
                "eval-macrocycle-interface-developability@6",
                port_role="target_spec",
                manifest_doc=manifest_doc,
            ),
            (consumption_gate.PURPOSE_AUDIT_READONLY, False),
        )
        self.assertEqual(
            consumption_gate.downstream_purpose_for_capability(
                "eval-macrocycle-interface-developability@6",
                manifest_doc=manifest_doc,
            ),
            consumption_gate.PURPOSE_RAW_COVALENT,
        )
        self.assertTrue(
            consumption_gate.governed_structural_method(
                None, "eval-macrocycle-interface-developability@6", document=manifest_doc
            )
        )

    def test_provenance_releases_preserve_ports_siblings_and_frozen_bindings(self):
        collections = ["macrocycle_design", "protein_design", "fold_orthogonal"]
        fresh = capability_views.freeze_scope({"capability_collections": collections})
        granted = {row["method"] for row in fresh["capability_options"]}
        self.assertIn("colabfold-af2-fold@1", granted)
        for name, prior, current in (
            ("eval-macrocycle-orthogonal-consensus", "5", "7"),
            ("eval-protein-binder-standard", "4", "5"),
            ("colabfold-mmseqs-search", "1", "2"),
        ):
            older, newer = f"{name}@{prior}", f"{name}@{current}"
            with self.subTest(capability=newer):
                self.assertIn(newer, granted)
                self.assertNotIn(older, granted)
                self.assertEqual(version_routing.family_declaration(name)["verified_default"], newer)
                saved, = frozen_options(older)
                restored = goal._discover([older], [saved["provider"]],
                                          required_providers={older: saved["provider_digest"]})
                self.assertEqual(restored[older][0].pin.digest, saved["provider_digest"])
                current_option = next(o for o in fresh["capability_options"] if o["method"] == newer)
                from gx_core.capabilities.manifest import ordered_input_roles
                def manifest(option):
                    package = option["provider"].replace("@", "/")
                    return json.loads((GX_H / "plugins/installed" / package / "methods" / (name + ".json")).read_bytes())["manifest"]
                before, after = manifest(saved), manifest(current_option)
                for role in ordered_input_roles(before):
                    self.assertEqual(consumption_gate.resolve_port_purpose(older, port_role=role, manifest_doc=before),
                                     consumption_gate.resolve_port_purpose(newer, port_role=role, manifest_doc=after))

    def test_02_catalog_taxonomy_and_goal_binding_parameters(self) -> None:
        by_cap = {m["capability_version"]: m for m in catalog_index.installed_methods(registered_only=True)}
        card = by_cap["eval-macrocycle-interface-developability@7"]
        self.assertEqual(card["provider"], "org.gx.eval-cards.macrocycle-rosetta@1.0.0")
        self.assertIn("evaluation", card["views"])
        self.assertEqual(card["selection_weight"], 88)
        self.assertEqual(card["selection_tier"], "primary_eval_card")
        self.assertIn("cyclic_peptide", card["object_tags"])
        self.assertTrue(card["eval_card"]["cannot_override_pose_rmsd_failure"])

        plugin_mod = _load_module("ec4_v6_plugin_ut", EC4_V6_DIR / "plugin.py")
        bound_inputs, bound_params = plugin_mod.bind(None, "eval-macrocycle-interface-developability@6", ["s1", "t1"], {})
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

            m_pass = work / "pass.json"
            m_pass.write_text(json.dumps({
                "mode": "complex",
                "cyclized_in_pyrosetta": True,
                "binder_sap": 14.13,
                "ddg_reu": -45.42,
                "dsasa_a2": 1399.8,
                "shape_complementarity_sc": 0.7858,
                "buried_unsat_hbonds": 0,
            }), encoding="utf-8")
            out_pass = work / "out_pass"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V6_SCRIPT),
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
            self.assertEqual(rep["capability"], "eval-macrocycle-interface-developability@6")
            self.assertEqual((rep["disposition"], rep["interface_passed"], rep["passed"]), ("PASS", 1, 1))

            m_mono = work / "mono.json"
            m_mono.write_text(json.dumps({
                "mode": "monomer",
                "cyclized_in_pyrosetta": True,
                "binder_sap": 12.0,
            }), encoding="utf-8")
            out_mono = work / "out_mono"
            proc_m = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V6_SCRIPT),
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

            proc_fail = subprocess.run(
                [
                    sys.executable, "-B", str(EC4_V6_SCRIPT),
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

    def test_04_cli_plugin_verify_passes_for_1_6_1_with_zero_undeclared_ports(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "verify", "org.gx.eval-cards.macrocycle-rosetta@1.0.0"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["failures"], {})
        self.assertEqual(len(doc["plugins"]), 1)
        self.assertNotIn("undeclared_ports", doc["plugins"][0])

    def test_05_ec4_v6_projects_derived_analysis_not_experimental_measurement_while_wetlab_stays_experimental(self) -> None:
        manifest_doc = json.loads(EC4_V6_MANIFEST_PATH.read_text(encoding="utf-8"))["manifest"]
        ec4_output_decl = manifest_doc["outputs"][0]
        self.assertEqual(ec4_output_decl["nature"], "analysis")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            self.addCleanup(conn.close)
            run_id = "gxr_ec4_v6_nature"
            _seed_run(conn, run_id)

            # 1) Crystal input (experimental archive coordinate file) + target spec
            crys_path = work / "9HGD_crystal.cif"
            crys_path.write_text("data_9HGD\n#\n", encoding="utf-8")
            crys_art = _publish_file(conn, assets, run_id=run_id, namespace=f"{run_id}/inputs",
                                     rel_path="9HGD_crystal.cif", src=crys_path, kind="mmcif_structure")
            tspec_path = work / "target-spec.json"
            tspec_path.write_text(json.dumps({"schema": "gx.target_spec/2", "target_id": "9HGD_A"}), encoding="utf-8")
            tspec_art = _publish_file(conn, assets, run_id=run_id, namespace=f"{run_id}/inputs",
                                      rel_path="target-spec.json", src=tspec_path, kind="target_spec")

            # 2) Real wet-lab / instrument assay output (nature='observed')
            assay_decl = {
                "name": "assay.json",
                "kind": "file:json_report",
                "required": True,
                "nature": "observed",
                "metric_specs": {
                    "kd_nm": {"reader": "json/1", "op": "decimal/1", "pointer": "/kd_nm", "unit": "nM", "places": 1}
                },
            }
            assay_path = work / "assay.json"
            assay_path.write_text(json.dumps({"kd_nm": 12.5}), encoding="utf-8")

            def _seed_manifest_and_settle(
                job_id: str,
                cap_id: str,
                cap_ver: str,
                admission_inputs: list[dict],
                output_decl: dict,
                src_path: Path,
                out_kind: str,
            ) -> dict:
                _seed_job_for_settle(
                    conn, assets, run_id=run_id, job_id=job_id, capability_id=cap_id,
                    capability_version=cap_ver, admission_inputs=admission_inputs,
                    outputs_contract=[output_decl], staging_dir=work / f"s_{job_id}", status="RUNNING",
                )
                art = _publish_file(
                    conn, assets, run_id=run_id, namespace=f"{run_id}/jobs/{job_id}",
                    rel_path=output_decl["name"], src=src_path, kind=out_kind, job_id=job_id,
                )
                # Persist frozen execution manifest matching live GX admission/completion shape
                cursor_now = int(conn.execute(
                    "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)
                ).fetchone()[0])
                in_manifest_ref = conn.execute(
                    "SELECT input_manifest_ref FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()[0]
                in_manifest_sha = assets.describe(in_manifest_ref)["sha256"]
                admission_doc = {
                    "schema": "gx.execution_manifest_admission/1",
                    "job_id": job_id,
                    "run_id": run_id,
                    "capability": {"id": cap_id, "version": cap_ver, "sha256": gx_ids.sha256_of_obj([cap_id, cap_ver])},
                    "reproducibility": {"level": "seeded"},
                    "provenance_cursor": cursor_now,
                    "source": {"files": {}},
                    "model": {"weights": []},
                    "input_manifest": {"artifact_ref": in_manifest_ref, "sha256": in_manifest_sha},
                    "inputs": admission_inputs,
                    "output_declarations": [output_decl],
                }
                adm_sha = gx_ids.sha256_of_obj(admission_doc)
                source_roles = output_decl.get("source_roles")
                bound_sources = [dict(i) for i in admission_inputs if source_roles is None or i["role"] in source_roles]
                completion_doc = {
                    "schema": "gx.execution_manifest_completion/1",
                    "job_id": job_id,
                    "run_id": run_id,
                    "admission_sha256": adm_sha,
                    "status": "SUCCEEDED",
                    "outputs": [{
                        "name": output_decl["name"],
                        "output_name": output_decl["name"],
                        "declaration_name": output_decl["name"],
                        "nature": output_decl.get("nature", "unclassified"),
                        "source_inputs": bound_sources,
                        "artifact_ref": art["artifact_ref"],
                        "sha256": art["sha256"],
                        "kind": out_kind,
                        "bytes": src_path.stat().st_size,
                    }],
                }
                comp_sha = gx_ids.sha256_of_obj(completion_doc)
                with store.transaction(conn, transaction_owner="TestEC4V6", operation=f"settle_{job_id}", run_id=run_id) as tx:
                    tx.execute(
                        "INSERT OR REPLACE INTO p0_execution_manifests(job_id, admission_json, admission_sha256, completion_json, completion_sha256) VALUES(?,?,?,?,?)",
                        (job_id, json.dumps(admission_doc), adm_sha, json.dumps(completion_doc), comp_sha),
                    )
                    tx.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id=?", (job_id,))
                return art

            assay_art = _seed_manifest_and_settle(
                "gxj_wetlab", "spr-binding-assay", "1", [], assay_decl, assay_path, "json_report",
            )

            # 3) Model-predicted structure output (nature='model_prediction')
            pred_decl = {"name": "pred.cif", "kind": "file:mmcif_structure", "required": True, "nature": "model_prediction"}
            pred_path = work / "pred.cif"
            pred_path.write_text("data_pred\n#\n", encoding="utf-8")
            pred_art = _seed_manifest_and_settle(
                "gxj_fold", "af2-macrocycle-cofold-eval", "4", [], pred_decl, pred_path, "mmcif_structure",
            )

            # 4) EC4@6 on crystal input AND EC4@6 on predicted structure input using the real signed output_declaration
            def _settle_ec4(job_id: str, struct_art: dict, report_doc: dict) -> dict:
                rpath = work / f"{job_id}_dev.json"
                rpath.write_text(json.dumps(report_doc), encoding="utf-8")
                return _seed_manifest_and_settle(
                    job_id,
                    "eval-macrocycle-interface-developability",
                    "6",
                    [
                        {"role": "structure", "artifact_ref": struct_art["artifact_ref"], "sha256": struct_art["sha256"]},
                        {"role": "target_spec", "artifact_ref": tspec_art["artifact_ref"], "sha256": tspec_art["sha256"]},
                    ],
                    ec4_output_decl,
                    rpath,
                    "json_report",
                )

            ec4_crys_art = _settle_ec4("gxj_ec4_crys", crys_art, {
                "schema": "gx.eval_card_developability/2",
                "eval_card": "eval-macrocycle-interface-developability@6",
                "structure_sha256": crys_art["sha256"],
                "passed": 1, "interface_passed": 1,
            })
            ec4_pred_art = _settle_ec4("gxj_ec4_pred", pred_art, {
                "schema": "gx.eval_card_developability/2",
                "eval_card": "eval-macrocycle-interface-developability@6",
                "structure_sha256": pred_art["sha256"],
                "passed": 1, "interface_passed": 1,
            })

            # Verify authoritative formal reading provenance directly through v623_endpoint_use._resolve_reading_provenance
            def _formal_source_type(job_id: str, art: dict, metric_id: str, output_name: str, pointer: str) -> str:
                detail = {
                    "artifact_ref": art["artifact_ref"],
                    "job_id": job_id,
                    "metric_id": metric_id,
                    "output_name": output_name,
                    "selectors": {"pointer": pointer},
                }
                rec = v623_endpoint_use._resolve_reading_provenance(
                    conn, run_id, detail, art["artifact_ref"],
                    as_of_seq=None, manifest_cache={}, artifact_cache={}, doc_cache={},
                )
                return rec["source_type"]

            # Use the signed output declaration for each released method, all the way to a formal reading.
            for package, ref, metric, value in (
                ("org.gx.eval-cards.macrocycle/1.5.1", "eval-macrocycle-orthogonal-consensus@5", "promotable", {"promotable": 1}),
                ("org.gx.eval-cards.macrocycle/1.3.1", "eval-protein-binder-standard@5", "passed", {"passed": 1}),
                ("org.gx.model-colabfold/1.0.1", "colabfold-mmseqs-search@2", "msa_depth", {"denominators": {"msa_depth": 4}}),
            ):
                with self.subTest(capability=ref):
                    name, version = ref.split("@")
                    manifest = GX_H / "plugins" / "installed" / package / "methods" / (name + ".json")
                    summary, *originals = json.loads(manifest.read_bytes())["manifest"]["outputs"]
                    self.assertTrue(all(o["nature"] == "observed" for o in originals))
                    outfile = work / summary["name"]
                    outfile.write_text(json.dumps(value))
                    job = "gxj_" + metric
                    result = _seed_manifest_and_settle(job, name, version, [], summary, outfile, "json_report")
                    pointer = summary["metric_specs"][metric]["pointer"]
                    self.assertEqual(_formal_source_type(job, result, metric, outfile.name, pointer), "derived_analysis")

            self.assertEqual(_formal_source_type("gxj_wetlab", assay_art, "kd_nm", "assay.json", "/kd_nm"), "experimental_measurement")
            self.assertEqual(_formal_source_type("gxj_ec4_crys", ec4_crys_art, "interface_passed", "developability-report.json", "/interface_passed"), "derived_analysis")
            self.assertEqual(_formal_source_type("gxj_ec4_pred", ec4_pred_art, "interface_passed", "developability-report.json", "/interface_passed"), "derived_analysis")

            # Upstream lineage distinguishes crystal input vs predicted-structure input cleanly.
            crys_cls = v62_outputs.classify(conn, run_id, ec4_crys_art["artifact_ref"])
            pred_cls = v62_outputs.classify(conn, run_id, ec4_pred_art["artifact_ref"])
            self.assertEqual(crys_cls["nature"], "analysis")
            self.assertEqual(pred_cls["nature"], "analysis")
            self.assertNotIn("model_prediction", crys_cls.get("upstream_natures") or [])
            self.assertIn("model_prediction", pred_cls.get("upstream_natures") or [])

            # Authorized downstream consumer can read the EC4@6 output without consumption_gate blockage.
            check = consumption_gate.check_artifact_consumable(
                conn, run_id, ec4_pred_art["artifact_ref"],
                consumer_capability="eval-protein-binder-standard@4",
                consumption_path="direct_artifact_ref",
            )
            self.assertIsInstance(check, dict)


if __name__ == "__main__":
    unittest.main()
