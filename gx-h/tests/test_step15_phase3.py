"""Step 15 (Phase 3) acceptance tests: thin contracts, nested recipe fix, prerequisite hints,
parameter_specs completeness & explicit {}, entry_action slice alignment, index v5,
3A.1 meter pilot, layered bool/parameterized controls, and deterministic 3-layer autonomy.
"""
from __future__ import annotations

from copy import deepcopy
import ast
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.capabilities import contract as capability_contract, registry, shipped
from gx_core.context import Ctx, Principal
from gx_core.domain import ids
from gx_core.errors import HoldActive, SchemaInvalid
from gx_core.jobs import verification as job_verification
from gx_core.persistence import store
from gx_core.p0 import (
    catalog_index,
    prerequisites,
    project_drafts,
    python_transform,
    recipe_archive,
    recipe_stages,
    recipe_views,
    v6_jobs,
    v6_native,
    v6_recipes,
    v62_catalog,
    v62_evidence,
    v62_native,
)
from gx_core.plugins import catalog as plugin_catalog, loader as plugin_loader, static_catalog_index
from gx_core.artifacts.service import ArtifactService
from gx_libs.gx_plugin_build import thin_compiler
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step10_batch2_stage2c_1 import _build_isolated_station
from tests.test_step13_three_dim_slimming import (
    METER_BALANCE_CAP,
    METER_INGEST_CAP,
    _make_branch,
    _write_meter_spec,
    _write_telemetry,
)


HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
STEP15_BASE_COMMIT = "1b3c38eb818492e7be136107a1faec9ed6776269"
STEP15_PRE_DEADCODE_COMMIT = "933092d6119332317a6cec8d0aa8c2b21cf13883"
STEP15_MAIN_R01_TIP = "c065041115aa13829c375ad4ec0342f038d6f129"
STEP15_FINAL_CODE_COMMIT = "a0449f2dec63a734e6efa6fa928c28ce51f22a64"
METER_INGEST_V2 = "meter-telemetry-ingest@2"
METER_BALANCE_V2 = "meter-energy-balance@2"


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=REPO_ROOT, text=True)


def _func_source(source: str, name: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"Function {name!r} not found")


def _grant_custom_cap(conn, rid: str, *, cap_id: str, version: str = "1", argv: list[str], outputs: list[dict],
                      parameter_defaults: dict | None = None, applicable_domain: dict | None = None) -> tuple[str, dict]:
    ctx_adm = Ctx(conn=conn, principal=Principal(subject="test", scope="operator"))
    shipped.ensure(ctx_adm, shipped.GRID)
    bundle = json.loads(ids.canonical_json(registry.candidate(conn, shipped.GRID)["bundle"]))
    bundle.pop("parser", None)
    m = bundle["manifest"]
    m["capability_id"] = cap_id
    m["version"] = version
    m["entry"] = {"argv_template": argv}
    m["outputs"] = outputs
    if parameter_defaults is not None:
        m["parameter_defaults"] = dict(parameter_defaults)
    else:
        m.pop("parameter_defaults", None)
    m["applicable_domain"] = applicable_domain if applicable_domain is not None else {}
    cap = f"{cap_id}@{version}"
    registry.register_candidate(ctx_adm, bundle)
    with store.transaction(conn, transaction_owner="Test", operation=f"grant_{cap_id}", run_id=rid):
        conn.execute("UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id=? AND version=?", (cap_id, version))
        view = registry.candidate(conn, cap)
        dig = shipped.portable_digest(view["bundle"])
        arow = registry.asset_row(conn, cap_id, version)
        caps = json.loads(conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0])
        caps[cap] = dig
        conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps), rid))
        rinp = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
        psig = capability_contract.project_parameter_specs(view["manifest"])
        ge = {
            "capability_version": cap, "capability_id": cap_id, "version": version,
            "portable_sha256": dig, "manifest_sha256": arow["content_sha256"],
            "content_artifact_ref": arow["content_artifact_ref"],
            "applicable_domain": view["manifest"].get("applicable_domain"),
            "outputs": capability_contract.project_manifest_outputs(view["manifest"]),
            **({"parameter_specs": psig} if psig is not None else {}),
            **({"parameter_defaults": dict(parameter_defaults)} if parameter_defaults else {}),
        }
        rinp["inputs"]["capability_catalog"].append(ge)
        pb = rinp.get("plugin_binding") or rinp["inputs"].get("plugin_binding")
        if isinstance(pb, dict) and isinstance(pb.get("capabilities"), list):
            pb["capabilities"].append({k: ge[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")})
        if isinstance(rinp["inputs"].get("capabilities"), list):
            rinp["inputs"]["capabilities"].append(cap)
        if isinstance(rinp["inputs"].get("p0_spec", {}).get("capabilities"), list):
            rinp["inputs"]["p0_spec"]["capabilities"].append(cap)
        if isinstance(rinp["inputs"].get("pi_method_groups"), dict):
            rinp["inputs"]["pi_method_groups"].setdefault("*", []).append(cap)
        conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp), rid))
    return cap, view["manifest"]


class TestStep15Phase3(unittest.TestCase):
    def test_01_nested_recipe_save_4combos_diamond_cycles_pins_and_cross_run(self):
        """Nested recipe save handles all 4 id/ver combos, diamond DAGs, cycles, pins,
        legacy pinless records, and cross-run instantiation without KeyError('reference')."""
        with tempfile.TemporaryDirectory(prefix="gx_s15_nested_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SN", m1=12.0)
            f_spec = _write_meter_spec(td / "spec.json", site_id="SN")
            with ResearchStudy(
                td / "ws1",
                spec_updates={
                    "project": "s15-nested",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry"},
                        {"path": str(f_spec), "role": "meter_spec"},
                    ],
                },
            ) as s:
                conn, rid = s.conn, s.run_id
                raw_ref, spec_ref = s.materials[0], s.materials[1]
                dec = s.call(s.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run meter ingest -> balance for nested recipe composition.",
                    "ops": [
                        _make_branch("b1"),
                        {
                            "op": "add_node", "branch": "local:b1", "node": "local:n_in",
                            "capability": METER_INGEST_CAP,
                            "inputs": [{"role": "raw_telemetry", "ref": raw_ref}],
                            "parameters": {}, "question": "Ingest telemetry.",
                        },
                        {
                            "op": "add_node", "branch": "local:b1", "node": "local:n_bal",
                            "capability": METER_BALANCE_CAP,
                            "inputs": [
                                {"role": "telemetry_series", "ref": "local:n_in", "output": "telemetry_series.json"},
                                {"role": "meter_spec", "ref": spec_ref},
                            ],
                            "depends_on": ["local:n_in"],
                            "parameters": {}, "question": "Check balance.",
                        },
                    ],
                }}, "run-nested-graph")
                n_in, n_bal = dec["aliases"]["local:n_in"], dec["aliases"]["local:n_bal"]
                s.settle(n_in)
                s.settle(n_bal)

                # Leaf staged recipe (step A only)
                leaf = v6_recipes.save(conn, rid, {
                    "recipe_id": "meter-leaf", "version": "1", "title": "Leaf ingest",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "a", "node_id": n_in}],
                    "inputs": [{"name": "raw", "artifact_ref": raw_ref}],
                    "decision_points": [{"step": "a", "output": "telemetry_series.json", "question": "Verify telemetry?"}],
                })
                leaf_def = json.loads(conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (leaf["reference"],)).fetchone()[0])
                self.assertIn("provider_pins", leaf_def)
                self.assertNotIn("descendants", leaf_def)

                # Two distinct mid-level children both wrapping the SAME leaf -> sets up a diamond DAG!
                child1 = v6_recipes.save(conn, rid, {
                    "recipe_id": "meter-child-one", "version": "1", "title": "Child one",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "c1a", "node_id": n_in}],
                    "inputs": [{"name": "raw1", "artifact_ref": raw_ref}],
                    "children": [{"recipe": leaf["reference"], "digest": leaf["digest"],
                                  "steps": {"a": "c1a"}, "inputs": {"raw": "raw1"}}],
                })
                child2 = v6_recipes.save(conn, rid, {
                    "recipe_id": "meter-child-two", "version": "1", "title": "Child two",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "c2a", "node_id": n_in}, {"slot": "c2e", "node_id": n_bal}],
                    "inputs": [{"name": "raw2", "artifact_ref": raw_ref}, {"name": "spec2", "artifact_ref": spec_ref}],
                    "children": [{"recipe": leaf["reference"], "digest": leaf["digest"],
                                  "steps": {"a": "c2a"}, "inputs": {"raw": "raw2"}}],
                })

                # Diamond parent referencing BOTH child1 and child2 (shared leaf MUST PASS!)
                # Test ALL 4 (recipe_id, version) combinations!
                combos = [
                    ("meter-diamond-parent", "1"),
                    ("meter-diamond-id-only", None),
                    (None, "v-explicit"),
                    (None, None),
                ]
                saved_parents = []
                for rid_arg, ver_arg in combos:
                    payload = {
                        "title": "Diamond Meter Parent",
                        "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                        "nodes": [{"slot": "p_in", "node_id": n_in}, {"slot": "p_bal", "node_id": n_bal}],
                        "inputs": [{"name": "p_raw", "artifact_ref": raw_ref}, {"name": "p_spec", "artifact_ref": spec_ref}],
                        "children": [
                            {"recipe": child1["reference"], "digest": child1["digest"],
                             "steps": {"c1a": "p_in"}, "inputs": {"raw1": "p_raw"}},
                            {"recipe": child2["reference"], "digest": child2["digest"],
                             "steps": {"c2a": "p_in", "c2e": "p_bal"}, "inputs": {"raw2": "p_raw", "spec2": "p_spec"}},
                        ],
                    }
                    if rid_arg is not None:
                        payload["recipe_id"] = rid_arg
                    if ver_arg is not None:
                        payload["version"] = ver_arg
                    card = v6_recipes.save(conn, rid, payload)
                    saved_parents.append(card)
                    pdef = json.loads(conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (card["reference"],)).fetchone()[0])
                    self.assertEqual(len(pdef["children"]), 2)
                    self.assertIn("provider_pins", pdef)
                    self.assertNotIn("descendants", pdef)
                self.assertEqual(saved_parents[0]["reference"], "meter-diamond-parent@1")
                self.assertTrue(saved_parents[1]["reference"].startswith("meter-diamond-id-only@v-"))
                self.assertTrue(saved_parents[2]["reference"].endswith("@v-explicit"))
                self.assertIn("@v-", saved_parents[3]["reference"])

                # Cycle rejections: parent == direct child, parent == transitive leaf!
                for cyc_id, cyc_ver in (("meter-child-one", "1"), ("meter-leaf", "1")):
                    with self.assertRaises(SchemaInvalid) as cyc_err:
                        v6_recipes.save(conn, rid, {
                            "recipe_id": cyc_id, "version": cyc_ver, "title": "Cycle attempt",
                            "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                            "nodes": [{"slot": "p_in", "node_id": n_in}],
                            "inputs": [{"name": "p_raw", "artifact_ref": raw_ref}],
                            "children": [{"recipe": child1["reference"], "digest": child1["digest"],
                                          "steps": {"c1a": "p_in"}, "inputs": {"raw1": "p_raw"}}],
                        })
                    self.assertIn("acyclic", cyc_err.exception.message.lower())

                # Mismatched provider pin on child MUST be rejected!
                tampered_pin_def = deepcopy(leaf_def)
                tampered_pin_def["reference"] = "meter-leaf-badpin@1"
                tampered_pin_def["provider_pins"][METER_INGEST_CAP]["plugin"]["sha256"] = "0" * 64
                tampered_dig = ids.sha256_of_obj(tampered_pin_def)
                with store.transaction(conn, transaction_owner="Test", operation="seed_badpin", run_id=rid):
                    conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        ("meter-leaf-badpin@1", tampered_dig, ids.canonical_json(tampered_pin_def), rid, "{}"),
                    )
                with self.assertRaises(SchemaInvalid):
                    v6_recipes.save(conn, rid, {
                        "recipe_id": "parent-badpin", "version": "1", "title": "Bad pin parent",
                        "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                        "nodes": [{"slot": "p_in", "node_id": n_in}],
                        "inputs": [{"name": "p_raw", "artifact_ref": raw_ref}],
                        "children": [{"recipe": "meter-leaf-badpin@1", "digest": tampered_dig,
                                      "steps": {"a": "p_in"}, "inputs": {"raw": "p_raw"}}],
                    })

                # Legacy pinless child record MUST NOT be wildcard-matched by a new pinned parent,
                # while idempotent re-save of a legacy pinless parent wrapping that pinless child passes!
                pinless_leaf = deepcopy(leaf_def)
                pinless_leaf.pop("provider_pins", None)
                pinless_leaf["reference"] = "meter-leaf-legacy@1"
                pinless_leaf_dig = ids.sha256_of_obj(pinless_leaf)
                pinless_parent = deepcopy(pinless_leaf)
                pinless_parent["reference"] = "meter-parent-legacy@1"
                pinless_parent["title"] = "Legacy pinless parent"
                pinless_parent["children"] = [{"recipe": "meter-leaf-legacy@1", "digest": pinless_leaf_dig,
                                               "steps": {"a": "a"}, "inputs": {"raw": "raw"}}]
                pinless_parent_dig = ids.sha256_of_obj(pinless_parent)
                with store.transaction(conn, transaction_owner="Test", operation="seed_pinless", run_id=rid):
                    conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        ("meter-leaf-legacy@1", pinless_leaf_dig, ids.canonical_json(pinless_leaf), rid, "{}"),
                    )
                    conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        ("meter-parent-legacy@1", pinless_parent_dig, ids.canonical_json(pinless_parent), rid, "{}"),
                    )
                with self.assertRaises(SchemaInvalid):
                    v6_recipes.save(conn, rid, {
                        "recipe_id": "brand-new-pinned-parent", "version": "1", "title": "Cannot wildcard pinless",
                        "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                        "nodes": [{"slot": "a", "node_id": n_in}],
                        "inputs": [{"name": "raw", "artifact_ref": raw_ref}],
                        "children": [{"recipe": "meter-leaf-legacy@1", "digest": pinless_leaf_dig,
                                      "steps": {"a": "a"}, "inputs": {"raw": "raw"}}],
                    })
                idem_legacy = v6_recipes.save(conn, rid, {
                    "recipe_id": "meter-parent-legacy", "version": "1", "title": "Legacy pinless parent",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "a", "node_id": n_in}],
                    "inputs": [{"name": "raw", "artifact_ref": raw_ref}],
                    "children": [{"recipe": "meter-leaf-legacy@1", "digest": pinless_leaf_dig,
                                  "steps": {"a": "a"}, "inputs": {"raw": "raw"}}],
                })
                self.assertEqual(idem_legacy["digest"], pinless_parent_dig)

                # Export diamond parent + cross-run instantiate -> adopt -> settle!
                exported = recipe_archive.export(conn, "meter-diamond-parent@1")
                f_a2 = _write_telemetry(td / "a2.json", site_id="SN2", m1=25.0)
                f_spec2 = _write_meter_spec(td / "spec2.json", site_id="SN2")
                with ResearchStudy(
                    td / "ws2",
                    spec_updates={
                        "project": "s15-nested-r2",
                        "research_effort": "medium",
                        "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                        "input_files": [
                            {"path": str(f_a2), "role": "raw_telemetry"},
                            {"path": str(f_spec2), "role": "meter_spec"},
                        ],
                    },
                ) as s2:
                    recipe_archive.install(s2.conn, exported, exported["sha256"])
                    raw2, spec2 = s2.materials[0], s2.materials[1]
                    inst = v6_recipes.instantiate(
                        s2.conn, s2.run_id,
                        {
                            "recipe": "meter-diamond-parent@1",
                            "digest": saved_parents[0]["digest"],
                            "branch": "local:b_xrun",
                            "prefix": "xr",
                            "inputs": {"p_raw": raw2, "p_spec": spec2},
                        },
                        visible_refs={raw2, spec2},
                    )
                    dec2 = s2.call(s2.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Cross-run diamond nested recipe execution.",
                        "ops": [
                            _make_branch("b_xrun"),
                            *inst["ops"],
                        ],
                    }}, "xrun-diamond")
                    n1 = dec2["aliases"]["local:xr-p_in"]
                    n2 = dec2["aliases"]["local:xr-p_bal"]
                    s2.settle(n1)
                    s2.settle(n2)
                    out_ref = s2.conn.execute("SELECT result_ref FROM v6_nodes WHERE node_id=?", (n2,)).fetchone()[0]
                    bal_doc = ArtifactService(s2.conn).read_json(out_ref)
                    self.assertAlmostEqual(bal_doc["main_meter_kwh"], 52.0)
                    self.assertEqual(bal_doc["status"], "conserved")

    def test_02_prerequisites_failing_port_passthrough_swap_ambiguity_and_zero_slot(self):
        """Failing-port actual input wins over goal-v1.json (dual CSV swap/rename), multi-input
        ambiguity clears inputs/code/desc/note, and 0-input missing slot never borrows other slots."""
        with tempfile.TemporaryDirectory(prefix="gx_s15_prereq_") as tmp:
            td = Path(tmp)
            # Dual CSV files (non-JSON) + meter spec JSON so JSON-scoring bias exists!
            csv_a = td / "aaa_site_alpha.csv"
            csv_b = td / "zzz_site_beta.csv"
            csv_a.write_text("ts,kwh\n2026-12-18T00:00:00Z,10.0\n", encoding="utf-8")
            csv_b.write_text("ts,kwh\n2026-12-18T00:00:00Z,25.0\n", encoding="utf-8")
            # Renamed copy with reversed lexicographic order
            csv_r1 = td / "99_renamed_first.csv"
            csv_r2 = td / "01_renamed_second.csv"
            csv_r1.write_text("ts,kwh\n2026-12-18T00:00:00Z,11.0\n", encoding="utf-8")
            csv_r2.write_text("ts,kwh\n2026-12-18T00:00:00Z,22.0\n", encoding="utf-8")
            f_spec = _write_meter_spec(td / "spec.json", site_id="SP")

            # 1) Dual CSV swap & rename: failing port's actual CSV wins even when JSON files exist
            for idx, (p1, p2) in enumerate(((csv_a, csv_b), (csv_r1, csv_r2))):
                with ResearchStudy(
                    td / f"ws_swap_{idx}",
                    spec_updates={
                        "project": f"s15-prereq-swap-{idx}",
                        "research_effort": "medium",
                        "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                        "input_files": [
                            {"path": str(p1), "role": "raw_table_a"},
                            {"path": str(p2), "role": "raw_table_b"},
                            {"path": str(f_spec), "role": "meter_spec"},
                        ],
                    },
                ) as s:
                    ref1, ref2, spec_ref = s.materials[0], s.materials[1], s.materials[2]
                    # Register a non-bio strict-JSON capability so live check_input_contracts fires on CSV
                    ctx_adm = Ctx(conn=s.conn, principal=Principal(subject="test", scope="operator"))
                    shipped.ensure(ctx_adm, shipped.GRID)
                    bundle = json.loads(ids.canonical_json(registry.candidate(s.conn, shipped.GRID)["bundle"]))
                    bundle.pop("parser", None)
                    bundle["manifest"]["capability_id"] = "telemetry-json-check"
                    bundle["manifest"]["entry"] = {"argv_template": ["{env.python}", "-c", "pass", "{in.request}", "{out.dir}"]}
                    bundle["manifest"]["outputs"] = [{"kind": "file:json_report", "name": "out.json", "required": True, "nature": "analysis"}]
                    bundle["manifest"]["applicable_domain"] = {"request": {"media_type": "application/json", "accepts": "JSON telemetry request payload"}}
                    registry.register_candidate(ctx_adm, bundle)
                    with store.transaction(s.conn, transaction_owner="Test", operation="grant_jchk", run_id=s.run_id):
                        s.conn.execute("UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id='telemetry-json-check' AND version='1'")
                        view = registry.candidate(s.conn, "telemetry-json-check@1")
                        dig = shipped.portable_digest(view["bundle"])
                        arow = registry.asset_row(s.conn, "telemetry-json-check", "1")
                        caps = json.loads(s.conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()[0])
                        caps["telemetry-json-check@1"] = dig
                        s.conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps), s.run_id))
                        rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])
                        ge = {"capability_version": "telemetry-json-check@1", "capability_id": "telemetry-json-check", "version": "1",
                              "portable_sha256": dig, "manifest_sha256": arow["content_sha256"], "content_artifact_ref": arow["content_artifact_ref"]}
                        rinp["inputs"]["capability_catalog"].append(ge)
                        pb = rinp.get("plugin_binding") or rinp["inputs"].get("plugin_binding")
                        if isinstance(pb, dict) and isinstance(pb.get("capabilities"), list):
                            pb["capabilities"].append({k: ge[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")})
                        if isinstance(rinp["inputs"].get("capabilities"), list):
                            rinp["inputs"]["capabilities"].append("telemetry-json-check@1")
                        if isinstance(rinp["inputs"].get("p0_spec", {}).get("capabilities"), list):
                            rinp["inputs"]["p0_spec"]["capabilities"].append("telemetry-json-check@1")
                        if isinstance(rinp["inputs"].get("pi_method_groups"), dict):
                            rinp["inputs"]["pi_method_groups"].setdefault("*", []).append("telemetry-json-check@1")
                        s.conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp), s.run_id))

                    # Pass ref2 (second CSV) to JSON-expecting in.request port -> must pick ref2 (not spec.json or goal-v1.json)!
                    with self.assertRaises(SchemaInvalid) as err2:
                        s.call(s.lead, v6_native.DECIDE, {"decision": {
                            "rationale": "Try second CSV directly.",
                            "ops": [
                                _make_branch("b_csv2"),
                                {
                                    "op": "add_node", "branch": "local:b_csv2", "node": "local:n2",
                                    "capability": "telemetry-json-check@1",
                                    "inputs": [{"role": "request", "ref": ref2}],
                                    "parameters": {}, "question": "Check CSV 2.",
                                },
                            ],
                        }}, f"csv2-{idx}")
                    xform2 = next(e for e in err2.exception.details["prerequisite_receipt"]["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                    self.assertEqual(xform2["minimal_call"]["arguments"]["inputs"], [ref2])
                    self.assertIn(ref2, xform2["minimal_call"]["arguments"]["code"])
                    self.assertNotIn(ref1, xform2["minimal_call"]["arguments"]["code"])
                    self.assertNotIn(spec_ref, xform2["minimal_call"]["arguments"]["code"])

                    # Swap to ref1 -> must pick ref1!
                    with self.assertRaises(SchemaInvalid) as err1:
                        s.call(s.lead, v6_native.DECIDE, {"decision": {
                            "rationale": "Try first CSV directly.",
                            "ops": [
                                _make_branch("b_csv1"),
                                {
                                    "op": "add_node", "branch": "local:b_csv1", "node": "local:n1",
                                    "capability": "telemetry-json-check@1",
                                    "inputs": [{"role": "request", "ref": ref1}],
                                    "parameters": {}, "question": "Check CSV 1.",
                                },
                            ],
                        }}, f"csv1-{idx}")
                    xform1 = next(e for e in err1.exception.details["prerequisite_receipt"]["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                    self.assertEqual(xform1["minimal_call"]["arguments"]["inputs"], [ref1])
                    self.assertIn(ref1, xform1["minimal_call"]["arguments"]["code"])
                    self.assertNotIn(ref2, xform1["minimal_call"]["arguments"]["code"])
                    self.assertNotIn(spec_ref, xform1["minimal_call"]["arguments"]["code"])

                    # 2) Multi-input ambiguity: clears inputs=[], populates candidate_inputs, AND strips pre-selected ref from code/desc/note!
                    method = {
                        "capability_id": "grouped-csv-check", "version": "1",
                        "entry": {"argv_template": ["{env.python}", "run.py", "{in.series}", "{out.dir}"]},
                        "outputs": [{"name": "out.json", "kind": "file:json_report"}],
                        "method_card": {"family": "csv_test", "objective": "Consume JSON request"},
                        "applicable_domain": {"series": {"accepts": "JSON request payload"}},
                    }
                    profile = prerequisites._contract_profile(method, "series")
                    mats = prerequisites._visible_material_records(s.conn, s.run_id, {ref1, ref2, spec_ref}, {})
                    ranked = sorted(mats, key=lambda r: prerequisites._relevance_score(r, profile))
                    ambig_err = SchemaInvalid("Ambiguous multi-input failure", details={"reason": "input_contract_mismatch", "role": "series", "capability": "grouped-csv-check@1"})
                    ambig_op = {"op": "add_node", "node": "local:g1", "capability": "grouped-csv-check@1", "inputs": [ref1, ref2]}
                    act_refs, oth_refs = prerequisites._failing_port_input_refs(
                        ambig_op, ambig_err, "series", method,
                        node_input_edges={"local:g1": [{"role": "series", "ref": ref1}, {"role": "series", "ref": ref2}]},
                    )
                    self.assertEqual(act_refs, [ref1, ref2])
                    conv_amb = prerequisites._discover_conversion_entries(
                        s.conn, run_id=s.run_id, capability="grouped-csv-check@1", method=method, profile=profile,
                        materials=ranked, scope_info={"enabled": set(), "selectable": set()},
                        has_python_transform=True, actual_input_refs=act_refs, other_slot_refs=oth_refs,
                    )
                    xamb = next(e for e in conv_amb["entries"] if e["kind"] == "python_transform")
                    self.assertEqual(xamb["minimal_call"]["arguments"]["inputs"], [])
                    self.assertEqual(xamb["candidate_inputs"], [ref1, ref2])
                    for bad_ref in (ref1, ref2, spec_ref):
                        self.assertNotIn(bad_ref, xamb["minimal_call"]["arguments"]["code"])
                        self.assertNotIn(bad_ref, xamb["minimal_call"]["arguments"]["description"])
                    self.assertNotIn("INPUT_MAP[", xamb["minimal_call"]["arguments"]["code"])
                    self.assertIn("candidate_inputs", xamb["note"])
                    self.assertNotIn("in the same turn", xamb["note"])

            # 3) Truly missing 0-input slot MUST NOT borrow another slot's input across ALL equivalent named spellings!
            f_tel = _write_telemetry(td / "tel_only.json", site_id="S0")
            spellings = [
                ("role_ref", lambda t: [{"role": "telemetry_series", "ref": t}]),
                ("role_artifact_ref", lambda t: [{"role": "telemetry_series", "artifact_ref": t}]),
                ("dict_nested_ref", lambda t: {"telemetry_series": {"ref": t}}),
                ("padded_ref", lambda t: [{"role": "telemetry_series", "ref": f"  {t}  "}]),
                ("dict_str", lambda t: {"telemetry_series": t}),
            ]
            for sp_idx, (sp_label, mk_inp) in enumerate(spellings):
                with self.subTest(missing_slot_spelling=sp_label):
                    with ResearchStudy(
                        td / f"ws_zero_slot_{sp_idx}",
                        spec_updates={
                            "project": f"s15-prereq-zero-{sp_idx}",
                            "research_effort": "medium",
                            "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                            "input_files": [{"path": str(f_tel), "role": "raw_telemetry"}],
                        },
                    ) as s0:
                        tel_ref = s0.materials[0]
                        with self.assertRaises(SchemaInvalid) as err0:
                            s0.call(s0.lead, v6_native.DECIDE, {"decision": {
                                "rationale": f"Omit required meter_spec slot ({sp_label}).",
                                "ops": [
                                    _make_branch("b0"),
                                    {
                                        "op": "add_node", "branch": "local:b0", "node": "local:bal0",
                                        "capability": METER_BALANCE_CAP,
                                        "inputs": mk_inp(tel_ref),
                                        "parameters": {}, "question": "Missing meter_spec.",
                                    },
                                ],
                            }}, f"zero-slot-{sp_idx}")
                        rcpt0 = err0.exception.details["prerequisite_receipt"]
                        self.assertEqual(rcpt0["missing_prerequisite"]["role"], "meter_spec")
                        x0 = next(e for e in rcpt0["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                        self.assertEqual(x0["minimal_call"]["arguments"]["inputs"], [])
                        self.assertNotIn(tel_ref, x0["minimal_call"]["arguments"]["code"])
                        self.assertNotIn(tel_ref, x0.get("candidate_inputs", []))
                        self.assertEqual(len(x0.get("candidate_inputs", [])), 1)

            # 4) Explicit failing ref filtered empty MUST NOT auto-select an unrelated lone material!
            with ResearchStudy(
                td / "ws_filtered_empty",
                spec_updates={
                    "project": "s15-prereq-filtered-empty",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [{"path": str(f_tel), "role": "raw_telemetry"}],
                },
            ) as s_fe:
                tel_ref = s_fe.materials[0]
                m_bal = registry.candidate(s_fe.conn, METER_BALANCE_CAP)["manifest"]
                prof_ms = prerequisites._contract_profile(m_bal, "meter_spec")
                mats_fe = [{"artifact_ref": tel_ref, "filename": "tel_only.json", "ext": ".json", "media_type": "application/json", "role": "raw_telemetry"}]
                conv_fe = prerequisites._discover_conversion_entries(
                    s_fe.conn, run_id=s_fe.run_id, capability=METER_BALANCE_CAP, method=m_bal, profile=prof_ms,
                    materials=mats_fe, scope_info={"enabled": set(), "selectable": set()},
                    has_python_transform=True, actual_input_refs=["gxa_explicit_irrelevant_ref"], other_slot_refs=set(),
                )
                xfe = next(e for e in conv_fe["entries"] if e["kind"] == "python_transform")
                self.assertEqual(xfe["minimal_call"]["arguments"]["inputs"], [])
                self.assertNotIn(tel_ref, xfe["minimal_call"]["arguments"]["code"])
                self.assertEqual(xfe.get("candidate_inputs"), [tel_ref])

            # 5) Batch op-alias attribution (Codex R02 P1): dual-node add_node vs run_job (@2 & @1) + single run_job + no-jump guard!
            f_t0 = _write_telemetry(td / "dual_t0.json", site_id="S0")
            f_s0 = _write_meter_spec(td / "dual_s0_spec.json", site_id="S0")
            f_t2 = _write_telemetry(td / "dual_t2.json", site_id="S2")
            for cap_ver in (METER_BALANCE_V2, METER_BALANCE_CAP):
                cap_tag = cap_ver.replace("@", "_")
                for last_op in ("add_node", "run_job"):
                    with self.subTest(dual_cap=cap_ver, last_op=last_op):
                        with ResearchStudy(
                            td / f"ws_dual_{cap_tag}_{last_op}",
                            spec_updates={
                                "project": f"s15-dual-{cap_tag}-{last_op}",
                                "research_effort": "medium",
                                "capabilities": [cap_ver],
                                "input_files": [
                                    {"path": str(f_t0), "role": "telemetry_series"},
                                    {"path": str(f_s0), "role": "meter_spec"},
                                    {"path": str(f_t2), "role": "telemetry_series"},
                                ],
                            },
                        ) as sd:
                            t0, s0_spec, t2 = sd.materials[0], sd.materials[1], sd.materials[2]
                            with self.assertRaises(SchemaInvalid) as err_dual:
                                sd.call(sd.lead, v6_native.DECIDE, {"decision": {
                                    "rationale": f"Dual batch with {last_op} missing S2 meter_spec.",
                                    "ops": [
                                        _make_branch("b0"),
                                        {
                                            "op": "add_node", "branch": "local:b0", "node": "local:first",
                                            "capability": cap_ver,
                                            "inputs": [{"role": "telemetry_series", "ref": t0}, {"role": "meter_spec", "ref": s0_spec}],
                                            "parameters": {}, "question": "Complete S0 balance.",
                                        },
                                        {
                                            "op": last_op, "branch": "local:b0", "node": "local:bal0",
                                            "capability": cap_ver,
                                            "inputs": [{"role": "telemetry_series", "ref": t2}],
                                            "parameters": {}, "question": "Missing S2 meter_spec.",
                                        },
                                    ],
                                }}, f"dual-{cap_tag}-{last_op}")
                            self.assertEqual(err_dual.exception.details["field"], "ops[2].inputs")
                            rcpt_d = err_dual.exception.details["prerequisite_receipt"]
                            self.assertEqual(rcpt_d["missing_prerequisite"]["node_ref"], "local:bal0")
                            self.assertEqual(rcpt_d["missing_prerequisite"]["role"], "meter_spec")
                            xd = next(e for e in rcpt_d["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                            self.assertEqual(xd["minimal_call"]["arguments"]["inputs"], [])
                            self.assertNotIn(s0_spec, xd["minimal_call"]["arguments"]["code"])
                            self.assertNotIn(t2, xd.get("candidate_inputs", []))
                            persisted = [json.loads(r[0])["missing_prerequisite"]["node_ref"]
                                         for r in sd.conn.execute("SELECT receipt_json FROM p0_prerequisite_blocks").fetchall()]
                            self.assertEqual(persisted, ["local:bal0"])
                            self.assertEqual(sd.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            # Single run_job negative control -> produces full 3-part prerequisite receipt, 0 jobs
            with ResearchStudy(
                td / "ws_single_run_job",
                spec_updates={
                    "project": "s15-single-run-job",
                    "research_effort": "medium",
                    "capabilities": [METER_BALANCE_V2],
                    "input_files": [{"path": str(f_t2), "role": "telemetry_series"}],
                },
            ) as s_rj:
                t2 = s_rj.materials[0]
                with self.assertRaises(SchemaInvalid) as err_rj:
                    s_rj.call(s_rj.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Single run_job missing meter_spec.",
                        "ops": [
                            _make_branch("b0"),
                            {
                                "op": "run_job", "branch": "local:b0", "node": "local:bal0",
                                "capability": METER_BALANCE_V2,
                                "inputs": [{"role": "telemetry_series", "ref": t2}],
                                "parameters": {}, "question": "Single run_job missing meter_spec.",
                            },
                        ],
                    }}, "single-run-job")
                self.assertEqual(err_rj.exception.details["field"], "ops[1].inputs")
                rcpt_rj = err_rj.exception.details["prerequisite_receipt"]
                self.assertEqual(rcpt_rj["missing_prerequisite"]["node_ref"], "local:bal0")
                self.assertEqual(rcpt_rj["missing_prerequisite"]["role"], "meter_spec")
                xrj = next(e for e in rcpt_rj["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                self.assertEqual(xrj["minimal_call"]["arguments"]["inputs"], [])
                self.assertNotIn(t2, xrj.get("candidate_inputs", []))
                persisted_rj = [json.loads(r[0])["missing_prerequisite"]["node_ref"]
                                for r in s_rj.conn.execute("SELECT receipt_json FROM p0_prerequisite_blocks").fetchall()]
                self.assertEqual(persisted_rj, ["local:bal0"])
                self.assertEqual(s_rj.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            # Explicit ops[2] pointing to unresolvable op kind MUST NOT jump to ops[1]!
            no_jump_dec = {"ops": [{"op": "open_branch"}, {"op": "add_node", "node": "local:first", "capability": METER_BALANCE_V2}, {"op": "unknown_op", "node": "local:bad"}]}
            no_jump_err = SchemaInvalid("bad", details={"field": "ops[2].inputs", "capability": METER_BALANCE_V2, "reason": "missing_input_role", "role": "meter_spec"})
            self.assertIsNone(prerequisites._extract_failing_add_node(no_jump_dec, no_jump_err, {"enabled": {METER_BALANCE_V2}, "selectable": {}}))

    def test_03_index_v5_meter_v2_delivery_pinned_missing_and_7state_entry_action_slice(self):
        """PROJECTION_VERSION==5 invalidation + cold hit, 3A.1 @2 delivery chain, extra=1 rejection,
        @1/@2 coexistence without bleed, pinned_deployment_missing parity, and 7-state entry_action slice."""
        # 1) PROJECTION_VERSION == 5, stale v4 invalidation, and cold v5 index hit (no live fallback!)
        self.assertEqual(static_catalog_index.PROJECTION_VERSION, 5)
        static_catalog_index.clear_caches()
        loaded = static_catalog_index.load_valid(HARNESS_ROOT, config.CONFIG_DIR)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["projection_version"], 5)
        with tempfile.TemporaryDirectory(prefix="gx_s15_v4_") as tmp:
            cfg_copy = Path(tmp) / "config"
            shutil.copytree(config.CONFIG_DIR, cfg_copy)
            idx_p = cfg_copy / "static_catalog_index.json"
            wp_p = cfg_copy / "workflow_packages.json"
            v4_doc = json.loads(idx_p.read_text(encoding="utf-8"))
            v4_doc["projection_version"] = 4
            v4_bytes = json.dumps(v4_doc).encode("utf-8")
            idx_p.write_bytes(v4_bytes)
            # Sync pinned sha256 so line 334 invalidation_key & line 342 sha256 BOTH PASS,
            # proving line 364 (doc['projection_version'] != PROJECTION_VERSION) is the SOLE rejector!
            want_key_v5 = static_catalog_index.compute_invalidation_key(HARNESS_ROOT, cfg_copy)
            self.assertEqual(v4_doc["invalidation_key"], want_key_v5)
            wp_doc = json.loads(wp_p.read_text(encoding="utf-8"))
            wp_doc["static_catalog_index"]["invalidation_key"] = want_key_v5
            wp_doc["static_catalog_index"]["sha256"] = hashlib.sha256(v4_bytes).hexdigest()
            wp_p.write_text(json.dumps(wp_doc, indent=2) + "\n", encoding="utf-8")
            static_catalog_index.clear_caches()
            self.assertIsNone(static_catalog_index.load_valid(HARNESS_ROOT, cfg_copy))
            # Flip ONLY projection_version back to 5 (syncing sha256) -> load_valid succeeds immediately!
            v4_doc["projection_version"] = 5
            v5_bytes = json.dumps(v4_doc).encode("utf-8")
            idx_p.write_bytes(v5_bytes)
            wp_doc["static_catalog_index"]["sha256"] = hashlib.sha256(v5_bytes).hexdigest()
            wp_p.write_text(json.dumps(wp_doc, indent=2) + "\n", encoding="utf-8")
            static_catalog_index.clear_caches()
            loaded_v5_back = static_catalog_index.load_valid(HARNESS_ROOT, cfg_copy)
            self.assertIsNotNone(loaded_v5_back)
            self.assertEqual(loaded_v5_back["projection_version"], 5)
        static_catalog_index.clear_caches()
        catalog_index._installed.cache_clear()
        with (
            patch.object(static_catalog_index, "package_tree_signature", side_effect=AssertionError("MUST hit v5 static index, not live fallback!")),
            patch.object(static_catalog_index, "build_index", side_effect=AssertionError("MUST hit v5 static index, not live rebuild!")),
        ):
            installed = catalog_index.installed_methods()
        by_cap = {m["capability_version"]: m for m in installed}
        self.assertEqual(by_cap[METER_INGEST_V2].get("parameter_specs"), {})
        self.assertEqual(by_cap[METER_BALANCE_V2].get("parameter_specs"), {})
        self.assertNotIn("parameter_specs", by_cap[METER_INGEST_CAP])
        self.assertNotIn("parameter_specs", by_cap[METER_BALANCE_CAP])

        # 2) Direct bundle projection + _public_card re-projection + extra=1 refusal on @2
        bal_v2_bundle = json.loads((HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.1.0/methods/meter-energy-balance.json").read_text(encoding="utf-8"))
        bal_v1_bundle = json.loads((HARNESS_ROOT / "plugins/installed/org.gx.meter-energy-audit/1.0.0/methods/meter-energy-balance.json").read_text(encoding="utf-8"))
        self.assertEqual(capability_contract.project_parameter_specs(bal_v2_bundle["manifest"]), {})
        self.assertIsNone(capability_contract.project_parameter_specs(bal_v1_bundle["manifest"]))
        card_v2 = v62_catalog.card_from_bundle(bal_v2_bundle, "a" * 64)
        self.assertEqual(card_v2.get("parameter_specs"), {})
        card_v2_reread = v62_catalog._public_card(card_v2)
        self.assertEqual(card_v2_reread.get("parameter_specs"), {})
        self.assertEqual(ids.sha256_of_obj(card_v2), ids.sha256_of_obj(card_v2_reread))
        # Direct validate_declared_parameters accepts {} and rejects extra=1 on @2 (both full & entry-less)
        capability_contract.validate_declared_parameters(bal_v2_bundle["manifest"], {})
        with self.assertRaises(SchemaInvalid):
            capability_contract.validate_declared_parameters(bal_v2_bundle["manifest"], {"extra": 1})
        with self.assertRaises(SchemaInvalid):
            capability_contract.validate_declared_parameters(
                {"capability_version": METER_BALANCE_V2, "applicable_domain": {"gx.method_contract/1": {"parameter_specs": {}}}},
                {"extra": 1},
            )
        # @1 legacy undeclared remains no-op in validate_declared_parameters
        capability_contract.validate_declared_parameters(bal_v1_bundle["manifest"], {"legacy_extra": 1})

        # 3) Full delivery chain: Run freeze -> catalog_index.query detail (dispatch_example, after_selection, NO minimal_call)
        #    -> slice_steps -> gx_decide_revision -> settle with independent verifier; plus @1/@2 coexistence!
        with tempfile.TemporaryDirectory(prefix="gx_s15_m2_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SM2", m1=15.0)
            f_bad = _write_telemetry(td / "bad.json", site_id="SM2", m1=25.0, sub_scale=0.5)
            f_spec = _write_meter_spec(td / "spec.json", site_id="SM2")
            # Run with @1 and @2 side by side, plus independent verifier VERIFIED + CONTRADICTED receipts!
            with ResearchStudy(
                td / "ws_coexist",
                spec_updates={
                    "project": "s15-meter-coexist",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP, METER_INGEST_V2, METER_BALANCE_V2],
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry"},
                        {"path": str(f_spec), "role": "meter_spec"},
                        {"path": str(f_bad), "role": "raw_telemetry_bad"},
                    ],
                },
            ) as s:
                raw_ref, spec_ref, bad_raw_ref = s.materials[0], s.materials[1], s.materials[2]
                # Run freeze preserves parameter_specs == {} on @2 and omits on @1
                rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])
                cat_by_cap = {c["capability_version"]: c for c in rinp["inputs"]["capability_catalog"]}
                self.assertEqual(cat_by_cap[METER_BALANCE_V2].get("parameter_specs"), {})
                self.assertNotIn("parameter_specs", cat_by_cap[METER_BALANCE_CAP])

                # Exact detail query for @2: parameter_specs == {}, dispatch_example (NO minimal_call!)
                det_v2 = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": METER_BALANCE_V2}, "det-v2")
                self.assertEqual(det_v2.get("parameter_specs"), {})
                self.assertEqual(det_v2["spec"].get("parameter_specs"), {})
                self.assertIn("dispatch_example", det_v2)
                self.assertEqual(det_v2["dispatch_example"]["parameters"], {})
                self.assertNotIn("minimal_call", det_v2)

                # Execute BOTH @1 and @2 (plus a conservation-violated @2) in the same Run!
                dec = s.call(s.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run both @1 and @2 side by side plus a contradicted @2 control.",
                    "ops": [
                        _make_branch("b_coex", budget_jobs=8),
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:in1", "capability": METER_INGEST_CAP,
                         "inputs": [{"role": "raw_telemetry", "ref": raw_ref}], "parameters": {}, "question": "Ingest v1."},
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:bal1", "capability": METER_BALANCE_CAP,
                         "inputs": [{"role": "telemetry_series", "ref": "local:in1", "output": "telemetry_series.json"}, {"role": "meter_spec", "ref": spec_ref}],
                         "depends_on": ["local:in1"], "parameters": {}, "question": "Balance v1."},
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:in2", "capability": METER_INGEST_V2,
                         "inputs": [{"role": "raw_telemetry", "ref": raw_ref}], "parameters": {}, "question": "Ingest v2."},
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:bal2", "capability": METER_BALANCE_V2,
                         "inputs": [{"role": "telemetry_series", "ref": "local:in2", "output": "telemetry_series.json"}, {"role": "meter_spec", "ref": spec_ref}],
                         "depends_on": ["local:in2"], "parameters": {}, "question": "Balance v2."},
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:in2_bad", "capability": METER_INGEST_V2,
                         "inputs": [{"role": "raw_telemetry", "ref": bad_raw_ref}], "parameters": {}, "question": "Ingest v2 bad."},
                        {"op": "add_node", "branch": "local:b_coex", "node": "local:bal2_bad", "capability": METER_BALANCE_V2,
                         "inputs": [{"role": "telemetry_series", "ref": "local:in2_bad", "output": "telemetry_series.json"}, {"role": "meter_spec", "ref": spec_ref}],
                         "depends_on": ["local:in2_bad"], "parameters": {}, "question": "Balance v2 contradicted."},
                    ],
                }}, "coex-run")
                for lk in ("local:in1", "local:bal1", "local:in2", "local:bal2", "local:in2_bad", "local:bal2_bad"):
                    self.assertEqual(s.settle(dec["aliases"][lk])["status"], "SUCCEEDED")
                # Assert real independent verifier receipts via project_job_verification_state (NOT self-reported status alone!)
                in2_job = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (dec["aliases"]["local:in2"],)).fetchone()[0]
                bal2_job = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (dec["aliases"]["local:bal2"],)).fetchone()[0]
                bal2_bad_job = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (dec["aliases"]["local:bal2_bad"],)).fetchone()[0]
                vs_in2 = job_verification.project_job_verification_state(s.conn, s.run_id, in2_job)
                vs_bal2 = job_verification.project_job_verification_state(s.conn, s.run_id, bal2_job)
                vs_bad = job_verification.project_job_verification_state(s.conn, s.run_id, bal2_bad_job)
                self.assertIsNotNone(vs_in2)
                self.assertEqual(vs_in2.overall_verdict, "NOT_APPLICABLE")
                for vs, expected_verdict in ((vs_bal2, "VERIFIED"), (vs_bad, "CONTRADICTED")):
                    self.assertIsNotNone(vs)
                    self.assertTrue(vs.from_receipt_row)
                    self.assertEqual(vs.verifier_id, "org.gx.meter_energy.conservation_verifier/1")
                    self.assertTrue(isinstance(vs.verifier_digest, str) and len(vs.verifier_digest) == 64)
                    self.assertTrue(isinstance(vs.receipt_sha256, str) and len(vs.receipt_sha256) == 64)
                    self.assertTrue(vs.schema_valid)
                    self.assertEqual(vs.overall_verdict, expected_verdict)
                bal2_ref = s.conn.execute("SELECT result_ref FROM v6_nodes WHERE node_id=?", (dec["aliases"]["local:bal2"],)).fetchone()[0]
                self.assertEqual(ArtifactService(s.conn).read_json(bal2_ref)["status"], "conserved")

                # Extra unknown parameter rejected at formal gx_decide_revision on @2!
                lead2 = s.next_actor("run")
                with self.assertRaises(SchemaInvalid):
                    s.call(lead2, v6_native.DECIDE, {"decision": {
                        "rationale": "Pass unexpected parameter extra=1 to zero-param @2.",
                        "ops": [{"op": "add_node", "branch": dec["aliases"]["local:b_coex"], "node": "local:bad_extra",
                                 "capability": METER_BALANCE_V2,
                                 "inputs": [{"role": "telemetry_series", "ref": dec["aliases"]["local:in2"], "output": "telemetry_series.json"},
                                            {"role": "meter_spec", "ref": spec_ref}],
                                 "parameters": {"extra": 1}, "question": "Reject extra."}],
                    }}, "extra-param-reject")

                # Save @1 recipe & @2 recipe; slice @1 MUST stay no_declared_parameters (never borrow @2's {}!),
                # while slice @2 MUST be declared + submittable=True!
                r1 = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "meter-v1-rec", "version": "1", "title": "Meter v1",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "A", "node_id": dec["aliases"]["local:in1"]}, {"slot": "E", "node_id": dec["aliases"]["local:bal1"]}],
                    "inputs": [{"name": "raw", "artifact_ref": raw_ref}, {"name": "spec", "artifact_ref": spec_ref}],
                })
                r2 = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "meter-v2-rec", "version": "1", "title": "Meter v2",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "A", "node_id": dec["aliases"]["local:in2"]}, {"slot": "E", "node_id": dec["aliases"]["local:bal2"]}],
                    "inputs": [{"name": "raw", "artifact_ref": raw_ref}, {"name": "spec", "artifact_ref": spec_ref}],
                })
                sl1 = s.call(lead2, v62_native.QUERY, {"kind": "recipe", "reference": r1["reference"], "slice_steps": ["E"]}, "sl-v1")
                self.assertEqual(sl1["method_parameter_contracts"][0]["status"], "no_declared_parameters")
                self.assertIsNone(sl1["method_parameter_contracts"][0]["parameter_specs"])
                self.assertFalse(sl1["add_node_templates"][0]["submittable"])

                sl2 = s.call(lead2, v62_native.QUERY, {"kind": "recipe", "reference": r2["reference"], "slice_steps": ["E"]}, "sl-v2")
                self.assertEqual(sl2["method_parameter_contracts"][0]["status"], "declared")
                self.assertEqual(sl2["method_parameter_contracts"][0]["parameter_specs"], {})
                self.assertTrue(sl2["add_node_templates"][0]["submittable"])
                self.assertEqual(sl2["add_node_templates"][0]["add_node_draft"]["parameters"], {})
                r2_exported = recipe_archive.export(s.conn, r2["reference"])

            # 4) Unconditional select_capability_first vs select_then_execute assertions (no skippable if!)
            with ResearchStudy(
                td / "ws_sel_first",
                spec_updates={
                    "project": "s15-meter-sel-first",
                    "research_effort": "medium",
                    "capability_collections": ["meter_energy"],
                    "input_files": [{"path": str(f_a), "role": "raw_telemetry"}, {"path": str(f_spec), "role": "meter_spec"}],
                },
            ) as s_sel:
                recipe_archive.install(s_sel.conn, r2_exported, r2_exported["sha256"])
                rinp_sel = json.loads(s_sel.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s_sel.run_id,)).fetchone()[0])["inputs"]
                brief_sel = s_sel.brief(s_sel.lead)
                # 4a) Seat with gx_select_capability only -> select_capability_first (no after_selection) + slice submittable=False
                det_scf = catalog_index.query(
                    s_sel.conn, s_sel.run_id, brief_sel,
                    {"kind": "method", "reference": METER_BALANCE_V2}, rinp_sel,
                    available_tools={"gx_query_catalog", "gx_select_capability"},
                )
                self.assertEqual(det_scf["status"], "selectable")
                self.assertEqual(det_scf["parameter_specs"], {})
                self.assertEqual(det_scf["spec"]["parameter_specs"], {})
                self.assertEqual(det_scf["entry_action"]["action"], "select_capability_first")
                self.assertEqual(det_scf["dispatch_example"]["tool"], "gx_select_capability")
                self.assertNotIn("after_selection", det_scf["dispatch_example"])
                sl_scf = catalog_index.query(
                    s_sel.conn, s_sel.run_id, brief_sel,
                    {"kind": "recipe", "reference": r2_exported["reference"], "slice_steps": ["E"]}, rinp_sel,
                    available_tools={"gx_query_catalog", "gx_select_capability"},
                )
                self.assertFalse(sl_scf["add_node_templates"][0]["submittable"])
                self.assertEqual(sl_scf["add_node_templates"][0]["entry_action"]["action"], "select_capability_first")
                # 4b) Non-atomic selectable method on a current-policy Run Lead with BOTH gx_select_capability + gx_decide_revision
                #     -> select_capability_first WITH after_selection.parameters == {} AND slice submittable=False!
                from gx_core.p0 import atomic_select
                orig_scope = atomic_select.authorized_scope
                def _non_atomic_scope(*a, **kw):
                    sc = dict(orig_scope(*a, **kw))
                    sel = sc.get("selectable")
                    sc["selectable"] = {k: v for k, v in sel.items() if k != METER_BALANCE_V2} if isinstance(sel, dict) else (set(sel or ()) - {METER_BALANCE_V2})
                    return sc
                with patch.object(atomic_select, "authorized_scope", side_effect=_non_atomic_scope):
                    det_scf_after = catalog_index.query(
                        s_sel.conn, s_sel.run_id, brief_sel,
                        {"kind": "method", "reference": METER_BALANCE_V2}, rinp_sel,
                        available_tools={"gx_query_catalog", "gx_select_capability", "gx_decide_revision"},
                    )
                    self.assertEqual(det_scf_after["entry_action"]["action"], "select_capability_first")
                    self.assertEqual(det_scf_after["dispatch_example"]["tool"], "gx_select_capability")
                    self.assertEqual(det_scf_after["dispatch_example"]["after_selection"]["parameters"], {})
                    sl_scf_after = catalog_index.query(
                        s_sel.conn, s_sel.run_id, brief_sel,
                        {"kind": "recipe", "reference": r2_exported["reference"], "slice_steps": ["E"]}, rinp_sel,
                        available_tools={"gx_query_catalog", "gx_select_capability", "gx_decide_revision"},
                    )
                    self.assertFalse(sl_scf_after["add_node_templates"][0]["submittable"])
                    self.assertEqual(sl_scf_after["add_node_templates"][0]["entry_action"]["action"], "select_capability_first")
                # 4c) Modern Run Lead seat (with gx_decide_revision) -> select_then_execute + submittable=True
                det_ste = s_sel.call(s_sel.lead, v62_native.QUERY, {"kind": "method", "reference": METER_BALANCE_V2}, "det-ste")
                self.assertEqual(det_ste["entry_action"]["action"], "select_then_execute")
                self.assertEqual(det_ste["dispatch_example"]["parameters"], {})
                sl_ste = s_sel.call(s_sel.lead, v62_native.QUERY, {"kind": "recipe", "reference": r2_exported["reference"], "slice_steps": ["E"]}, "sl-ste")
                self.assertTrue(sl_ste["add_node_templates"][0]["submittable"])
                self.assertEqual(sl_ste["add_node_templates"][0]["entry_action"]["action"], "select_then_execute")

            # 5) pinned_deployment_missing top-level vs spec parameter_specs parity (Codex R03 §2)
            with ResearchStudy(
                td / "ws_pin_miss",
                spec_updates={
                    "project": "s15-pin-miss",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_V2, METER_BALANCE_V2],
                    "input_files": [{"path": str(f_a), "role": "raw_telemetry"}, {"path": str(f_spec), "role": "meter_spec"}],
                },
            ) as s_pm:
                # Simulate a historical pinned run whose frozen catalog entry lacked parameter_specs and package is absent
                rinp_pm = json.loads(s_pm.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s_pm.run_id,)).fetchone()[0])
                for item in rinp_pm["inputs"]["capability_catalog"]:
                    if item["capability_version"] == METER_BALANCE_V2:
                        item.pop("parameter_specs", None)
                        if isinstance(item.get("plugin"), dict):
                            item["plugin"]["sha256"] = "0" * 64
                with store.transaction(s_pm.conn, transaction_owner="Test", operation="sim_pin_miss", run_id=s_pm.run_id):
                    s_pm.conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp_pm), s_pm.run_id))
                det_pm = s_pm.call(s_pm.lead, v62_native.QUERY, {"kind": "method", "reference": METER_BALANCE_V2}, "det-pm")
                self.assertNotIn("parameter_specs", det_pm["spec"])
                self.assertNotIn("parameter_specs", det_pm)

        # 6) 7-state entry_action alignment in slice_recipe (5 named states + explicit default preview_then_adopt & open_module!)
        base_def = {
            "schema": "gx.research-recipe/4",
            "inputs": {"raw": {"kind": "run_input", "media_type": "application/json", "consumers": [{"step": "S", "input_index": 0}]}},
            "provider_pins": {"m-ea@1": {"plugin": {"id": "org.ex", "version": "1.0.0", "sha256": "3" * 64}}},
            "steps": [{
                "slot": "S", "capability": "m-ea@1", "method_digest": "4" * 64,
                "inputs": [{"input": "raw"}], "input_role_order": ["raw"],
                "outputs": [{"name": "out.json", "kind": "file:json_report", "nature": "analysis"}],
                "depends_on": [],
            }],
        }
        cases = [
            ("available", {"callable": True, "action": "execute"}, True),
            ("selectable", {"callable": True, "action": "select_then_execute"}, True),
            ("selectable", {"callable": True, "action": "select_capability_first", "exact_target": {"action": "enable", "method": "m-ea@1"}}, False),
            ("available", {"callable": False, "action": "read_only"}, False),
            ("unavailable", {"callable": False, "action": "unavailable"}, False),
            ("catalog_only", {"callable": False, "action": "unavailable"}, False),
            ("pinned_deployment_missing", {"callable": False, "action": "unavailable"}, False),
            # Explicit default: unlisted actions MUST yield submittable=False and preserve entry_action verbatim!
            ("available", {"callable": True, "action": "preview_then_adopt"}, False),
            ("available", {"callable": True, "action": "open_module"}, False),
        ]
        for st, ea, expected_sub in cases:
            row = {
                "kind": "method", "reference": "m-ea@1", "digest": "4" * 64,
                "provider": "org.ex@1.0.0", "provider_sha256": "3" * 64,
                "status": st, "entry_action": ea, "_spec": {"parameter_specs": {}},
            }
            sl = recipe_views.slice_recipe(base_def, "5" * 64, ["S"], reference="ea-rec@1", base_rows=[row], named_inputs=True, can_decide=True)
            tpl = sl["add_node_templates"][0]
            self.assertEqual(tpl["submittable"], expected_sub, f"Failed for status={st}, ea={ea}")
            self.assertEqual(tpl["entry_action"], ea)

    def test_04_parameterized_nonbio_controls_layered_bool_sensor_drift_and_literature_diff(self):
        """Layered 44-pair bool enum assertions (contract vs prepare with/without default),
        sensor_drift complete/partial/required-name controls, and literature-page@2 11-input offline diff."""
        # 1) Layered bool string-enum control (44 cases across 3 layers + real CPU job settlement!)
        bool_code = (
            "import json, os, sys; inp, flag, out_dir = sys.argv[1:4]; "
            "os.makedirs(out_dir, exist_ok=True); "
            "open(os.path.join(out_dir, 'res.json'), 'w').write(json.dumps(dict(flag=flag, type=type(flag).__name__)))"
        )
        bool_spec = {"strict_mode": {"type": "str", "choices": ["true", "false"], "description": "String bool enum"}}
        # 11 values tested across 4 configurations = 44 pairs!
        # Layer 1: direct validate_declared_parameters (with default & without default) -> ONLY "true"/"false" accepted!
        all_11 = ["true", "false", True, False, 1, 0, "1", "0", "yes", "no", " true "]
        with tempfile.TemporaryDirectory(prefix="gx_s15_bool_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SB", m1=10.0)
            with ResearchStudy(
                td / "ws_bool",
                spec_updates={
                    "project": "s15-bool-layers",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_V2],
                    "input_files": [{"path": str(f_a), "role": "raw_telemetry"}],
                },
            ) as s:
                raw_ref = s.materials[0]
                cap_def, man_def = _grant_custom_cap(
                    s.conn, s.run_id, cap_id="meter-bool-default",
                    argv=["{env.python}", "-I", "-B", "-c", bool_code, "{in.raw}", "{param.strict_mode}", "{out.dir}"],
                    outputs=[{"name": "res.json", "kind": "file:json_report", "required": True, "nature": "analysis"}],
                    parameter_defaults={"strict_mode": "true"},
                    applicable_domain={"gx.method_contract/1": {"parameter_specs": bool_spec}},
                )
                cap_req, man_req = _grant_custom_cap(
                    s.conn, s.run_id, cap_id="meter-bool-required",
                    argv=["{env.python}", "-I", "-B", "-c", bool_code, "{in.raw}", "{param.strict_mode}", "{out.dir}"],
                    outputs=[{"name": "res.json", "kind": "file:json_report", "required": True, "nature": "analysis"}],
                    parameter_defaults=None,
                    applicable_domain={"gx.method_contract/1": {"parameter_specs": bool_spec}},
                )
                # Layer 1A & 1B (22 pairs): direct validate_declared_parameters (both with & without default)
                for man in (man_def, man_req):
                    for val in all_11:
                        if val in ("true", "false") and type(val) is str:
                            capability_contract.validate_declared_parameters(man, {"strict_mode": val})
                        else:
                            with self.assertRaises(SchemaInvalid, msg=f"Direct contract must reject {val!r}"):
                                capability_contract.validate_declared_parameters(man, {"strict_mode": val})

                # Layer 2 (11 pairs): formal gx_decide_revision WITH string default "true"
                # -> accepts "true"/"false" AND coerces JSON True/False -> "true"/"false"; rejects the 7 other forms!
                br_dec = s.call(s.lead, v6_native.DECIDE, {"decision": {"rationale": "Open bool branch.", "ops": [_make_branch("b_bool", budget_jobs=12)]}}, "open-bool")
                br_id = br_dec["aliases"]["local:b_bool"]
                lead_cur = s.next_actor("run")
                for i, val in enumerate(all_11):
                    op = {"op": "add_node", "branch": br_id, "node": f"local:bd_{i}", "capability": cap_def,
                          "inputs": [{"role": "raw", "ref": raw_ref}], "parameters": {"strict_mode": val}, "question": f"Bool def {i}"}
                    if (type(val) is str and val in ("true", "false")) or type(val) is bool:
                        d_ok = s.call(lead_cur, v6_native.DECIDE, {"decision": {"rationale": f"Accept {val!r}.", "ops": [op]}}, f"bd-ok-{i}")
                        nid = d_ok["aliases"][f"local:bd_{i}"]
                        spec = json.loads(s.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()[0])
                        exp_str = ("true" if val else "false") if type(val) is bool else val
                        self.assertEqual(spec["parameters"]["strict_mode"], exp_str)
                        self.assertIs(type(spec["parameters"]["strict_mode"]), str)
                        row = s.settle(nid)
                        self.assertEqual(ArtifactService(s.conn).read_json(row["result_ref"]), {"flag": exp_str, "type": "str"})
                        lead_cur = s.next_actor("run")
                    else:
                        with self.assertRaises(SchemaInvalid, msg=f"prepare(with default) must reject {val!r}"):
                            s.call(lead_cur, v6_native.DECIDE, {"decision": {"rationale": f"Reject {val!r}.", "ops": [op]}}, f"bd-bad-{i}")

                # Layer 3 (11 pairs): formal gx_decide_revision WITHOUT default
                # -> ONLY "true"/"false" accepted; JSON True/False AND all 7 other forms REJECTED!
                for i, val in enumerate(all_11):
                    op = {"op": "add_node", "branch": br_id, "node": f"local:br_{i}", "capability": cap_req,
                          "inputs": [{"role": "raw", "ref": raw_ref}], "parameters": {"strict_mode": val}, "question": f"Bool req {i}"}
                    if type(val) is str and val in ("true", "false"):
                        d_ok = s.call(lead_cur, v6_native.DECIDE, {"decision": {"rationale": f"Accept {val!r}.", "ops": [op]}}, f"br-ok-{i}")
                        nid = d_ok["aliases"][f"local:br_{i}"]
                        row = s.settle(nid)
                        self.assertEqual(ArtifactService(s.conn).read_json(row["result_ref"]), {"flag": val, "type": "str"})
                        lead_cur = s.next_actor("run")
                    else:
                        with self.assertRaises(SchemaInvalid, msg=f"prepare(no default) must reject {val!r}"):
                            s.call(lead_cur, v6_native.DECIDE, {"decision": {"rationale": f"Reject {val!r}.", "ops": [op]}}, f"br-bad-{i}")

        # 2) Sensor-drift controls: real compile-time partial rejection, isolated-station full delivery -> slice -> settle, & required-param negative control!
        sensor_dir = HARNESS_ROOT / "tests/fixtures/step10_stage2c_1_sensor_drift"
        sensor_src = sensor_dir / "sensor_drift_calibration.py"
        with tempfile.TemporaryDirectory(prefix="gx_s15_sensor_") as tmp:
            td = Path(tmp)
            orig_src_text = sensor_src.read_text(encoding="utf-8")
            # 2a) Real compile-time rejection when baseline_offset is omitted from parameter_specs!
            partial_src = td / "sensor_partial.py"
            partial_spec_lines = orig_src_text.replace(
                '"baseline_offset": {', '"_removed_unused": {', 1,
            )
            # Remove baseline_offset key cleanly from GX_METHOD_SPEC.contract.parameter_specs via AST-safe replacement
            bad_spec_obj = thin_compiler.extract_method_spec(sensor_src)
            del bad_spec_obj["contract"]["parameter_specs"]["baseline_offset"]
            # Rewrite source with mutated GX_METHOD_SPEC literal (keeping the rest of the script identical)
            spec_start = orig_src_text.index("GX_METHOD_SPEC = {")
            spec_end = orig_src_text.index("\n\ndef ", spec_start)
            partial_src.write_text(
                orig_src_text[:spec_start] + "GX_METHOD_SPEC = " + repr(bad_spec_obj) + orig_src_text[spec_end:],
                encoding="utf-8",
            )
            with self.assertRaises(ValueError, msg="thin_compiler MUST reject partial parameter_specs missing baseline_offset"):
                thin_compiler.compile_package(partial_src, td / "sensor_partial_out")

            # 2b) Compile original (required baseline_offset) & verify contract + negative slice control
            pkg_orig = td / "sensor_orig"
            thin_compiler.compile_package(sensor_src, pkg_orig)
            man_orig = json.loads((pkg_orig / "methods/sensor-drift-calibration.json").read_text(encoding="utf-8"))["manifest"]
            self.assertEqual(capability_contract.method_contract_problems(man_orig), [])
            ps_orig = capability_contract.project_parameter_specs(man_orig)
            self.assertTrue(ps_orig["baseline_offset"]["required"])
            self.assertEqual(ps_orig["window_size"]["default"], 3)
            self.assertEqual(ps_orig["mode"]["default"], "linear")

            # Partial declaration & forbidden "default" inside manifest parameter_specs also rejected by contract + projection
            partial_man = deepcopy(man_orig)
            del partial_man["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]["baseline_offset"]
            probs = capability_contract.method_contract_problems(partial_man)
            self.assertTrue(any("missing declared parameter" in p and "baseline_offset" in p for p in probs), probs)
            self.assertIsNone(capability_contract.project_parameter_specs(partial_man))
            partial_card = v62_catalog.card_from_bundle({"manifest": partial_man}, "c" * 64)
            self.assertNotIn("parameter_specs", partial_card)
            bad_def_man = deepcopy(man_orig)
            bad_def_man["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]["baseline_offset"]["default"] = 0.0
            self.assertTrue(capability_contract.method_contract_problems(bad_def_man))
            self.assertIsNone(capability_contract.project_parameter_specs(bad_def_man))

            # Required baseline_offset negative slice control -> submittable=False + specific parameter:baseline_offset & missing_required_parameters!
            s_def = {
                "schema": "gx.research-recipe/4",
                "inputs": {"raw": {"kind": "run_input", "media_type": "application/json", "consumers": [{"step": "S", "input_index": 0}]}},
                "provider_pins": {"sensor-drift-calibration@1": {"plugin": {"id": "org.gx.sensor-drift-calibration", "version": "1.0.0", "sha256": "a" * 64}}},
                "steps": [{
                    "slot": "S", "capability": "sensor-drift-calibration@1", "method_digest": "b" * 64,
                    "inputs": [{"input": "raw"}], "input_role_order": ["raw_readings"],
                    "outputs": [{"name": "drift-diagnostics.json", "kind": "file:json_report", "nature": "analysis"}], "depends_on": [],
                }],
            }
            row_req = {
                "kind": "method", "reference": "sensor-drift-calibration@1", "digest": "b" * 64,
                "provider": "org.gx.sensor-drift-calibration@1.0.0", "provider_sha256": "a" * 64,
                "status": "available", "entry_action": {"callable": True, "action": "execute"},
                "_spec": {"parameter_specs": ps_orig},
            }
            sl_req = recipe_views.slice_recipe(s_def, "d" * 64, ["S"], reference="sd-req@1", base_rows=[row_req], named_inputs=True, can_decide=True)
            tpl_req = sl_req["add_node_templates"][0]
            self.assertFalse(tpl_req["submittable"])
            self.assertIn("parameter:baseline_offset", tpl_req["required_to_fill"])
            self.assertEqual(tpl_req["missing_required_parameters"], ["baseline_offset"])

            # 2c) Full-defaults sensor_drift copy: real compile -> isolated station install -> real catalog_index.query dispatch_example.parameters
            #     -> real slice_steps draft -> real gx_decide_revision submit & settle -> verify exact settled parameters match!
            full_spec_obj = thin_compiler.extract_method_spec(sensor_src)
            full_spec_obj["parameter_defaults"]["baseline_offset"] = 0.0
            full_src = td / "sensor_full_defaults.py"
            full_src.write_text(
                orig_src_text[:spec_start] + "GX_METHOD_SPEC = " + repr(full_spec_obj) + orig_src_text[spec_end:],
                encoding="utf-8",
            )
            pkg_full = td / "sensor_full_pkg"
            thin_compiler.compile_package(full_src, pkg_full)
            sha_full = plugin_catalog.package_digest(pkg_full)
            iso_home, _, _ = _build_isolated_station(td / "iso_sensor", [(pkg_full, sha_full)])
            probe_code = f"""
import json
from copy import deepcopy
from pathlib import Path
from gx_core import config
config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
from gx_core.artifacts.service import ArtifactService
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, cli, harness_policy, v6_native, v6_recipes, v62_native
from gx_core.persistence import store
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step13_three_dim_slimming import _make_branch

raw_p = Path({str(sensor_dir / 'raw_readings_pos.json')!r})
cal_p = Path({str(sensor_dir / 'cal_table.json')!r})

class _IsoSensorStudy(ResearchStudy):
    def _start_goal(self):
        budget = {{"job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200, "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}}
        spec = {{
            "project": "s15-sensor-full-iso",
            "mode": "goal",
            "objective": "Calibrate sensor drift diagnostics with full defaults.",
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "research_effort": "medium",
            "run_budget": budget,
            "workspace_budget": budget,
            "turn_token_budget": 1000,
            "capabilities": ["sensor-drift-calibration@1"],
            "input_files": [
                {{"path": str(raw_p), "role": "raw_readings"}},
                {{"path": str(cal_p), "role": "calibration_table"}},
            ],
        }}
        self.state.mkdir(parents=True, exist_ok=True)
        with native_state(self.state):
            conn = store.open_store(self.state / "gx.db")
            try:
                cli.start(conn, self.state, spec, run_key="s15-sensor-full")
            finally:
                conn.close()

with _IsoSensorStudy(Path({str(td / 'ws_sensor_iso')!r})) as ss:
    raw_ref, cal_ref = ss.materials[0], ss.materials[1]
    det = ss.call(ss.lead, v62_native.QUERY, {{"kind": "method", "reference": "sensor-drift-calibration@1"}}, "det-sd")
    expected_params = {{"baseline_offset": 0.0, "mode": "linear", "window_size": 3}}
    assert det["parameter_specs"]["baseline_offset"]["required"] is False
    assert det["dispatch_example"]["parameters"] == expected_params, det["dispatch_example"]
    d1 = ss.call(ss.lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Run full-defaults sensor-drift-calibration@1 via dispatch_example.parameters.",
        "ops": [
            _make_branch("b_sd", budget_jobs=4),
            {{
                "op": "add_node", "branch": "local:b_sd", "node": "local:sd1",
                "capability": "sensor-drift-calibration@1",
                "inputs": [{{"role": "raw_readings", "ref": raw_ref}}, {{"role": "calibration_table", "ref": cal_ref}}],
                "parameters": dict(det["dispatch_example"]["parameters"]),
                "question": "Calibrate sensor readings.",
            }},
        ],
    }}}}, "sd-run1")
    r1 = ss.settle(d1["aliases"]["local:sd1"])
    assert r1["status"] == "SUCCEEDED", r1
    j1 = ss.conn.execute("SELECT submit_intent_json FROM jobs WHERE job_id=?", (r1["job_id"],)).fetchone()[0]
    settled_params_1 = json.loads(j1)["parameters"]
    assert settled_params_1 == expected_params, settled_params_1
    rec = v6_recipes.save(ss.conn, ss.run_id, {{
        "recipe_id": "sensor-full-rec", "version": "1", "title": "Sensor full defaults",
        "units": "mV", "id_alignment": "sample_id", "missing_values": "reject",
        "nodes": [{{"slot": "S", "node_id": d1["aliases"]["local:sd1"]}}],
        "inputs": [{{"name": "raw", "artifact_ref": raw_ref}}, {{"name": "cal", "artifact_ref": cal_ref}}],
    }})
    lead2 = ss.next_actor("run")
    sl = ss.call(lead2, v62_native.QUERY, {{"kind": "recipe", "reference": rec["reference"], "slice_steps": ["S"]}}, "sl-sd")
    tpl = sl["add_node_templates"][0]
    assert tpl["submittable"] is True, tpl
    assert tpl["add_node_draft"]["parameters"] == det["dispatch_example"]["parameters"] == expected_params
    draft_op = deepcopy(tpl["add_node_draft"])
    draft_op.update(
        branch=d1["aliases"]["local:b_sd"], node="local:sd2",
        inputs=[{{"role": "raw_readings", "ref": raw_ref}}, {{"role": "calibration_table", "ref": cal_ref}}],
        question="Replay sliced sensor calibration with draft parameters.",
    )
    d2 = ss.call(lead2, v6_native.DECIDE, {{"decision": {{"rationale": "Submit sliced draft.", "ops": [draft_op]}}}}, "sd-run2")
    r2 = ss.settle(d2["aliases"]["local:sd2"])
    assert r2["status"] == "SUCCEEDED", r2
    j2 = ss.conn.execute("SELECT submit_intent_json FROM jobs WHERE job_id=?", (r2["job_id"],)).fetchone()[0]
    assert json.loads(j2)["parameters"] == expected_params
    out_doc = ArtifactService(ss.conn).read_json(r2["result_ref"])
    assert out_doc["sample_count"] == 3 and out_doc["calibration_applied_flag"] == 1
print("SENSOR_ISO_DELIVERY_OK")
"""
            iso_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_home}:{REPO_ROOT}"}
            iso_res = subprocess.run([sys.executable, "-B", "-c", probe_code], cwd=str(iso_home), env=iso_env, capture_output=True, text=True, check=False)
            self.assertEqual(iso_res.returncode, 0, f"Isolated sensor delivery failed:\nSTDOUT:\n{iso_res.stdout}\nSTDERR:\n{iso_res.stderr}")
            self.assertIn("SENSOR_ISO_DELIVERY_OK", iso_res.stdout)

        # 3) Isolated read-only diff on org.gx.publication-discovery/1.1.0 literature-page@2 (11 inputs + REAL offline replay, +0 pkg +0 method!)
        installed_dir = HARNESS_ROOT / "plugins/installed"
        pub_dir = installed_dir / "org.gx.publication-discovery/1.1.0"
        lit_man = json.loads((pub_dir / "methods/literature-page.json").read_text(encoding="utf-8"))["manifest"]
        lit_man_decl = deepcopy(lit_man)
        lit_man_decl.setdefault("applicable_domain", {}).setdefault("gx.method_contract/1", {})["parameter_specs"] = {
            "action": {"type": "str", "choices": ["next", "replay"], "description": "Pagination action"}
        }
        self.assertEqual(capability_contract.method_contract_problems(lit_man_decl), [])
        spec_mod = importlib.util.spec_from_file_location("_pub_disc_ro", pub_dir / "plugin.py")
        pub_mod = importlib.util.module_from_spec(spec_mod)
        spec_mod.loader.exec_module(pub_mod)
        class _DummyCtx:
            def job_output(self, ref, method, name): return ref
        lit_matrix = [
            {"action": "next"}, {"action": "replay"}, {}, {"action": "prev"}, {"action": ""},
            {"action": " next "}, {"action": 1}, {"action": True}, {"action": None},
            {"action": "next", "extra": 1}, {"extra": 1},
        ]
        for params in lit_matrix:
            try:
                pub_mod.validate(_DummyCtx(), "literature-page@2", ["gxa_snap"], params, producers={"gxa_snap": "literature-query@2"})
                hand_ok = True
            except Exception:
                hand_ok = False
            try:
                capability_contract.validate_declared_parameters(lit_man_decl, params)
                decl_ok = True
            except SchemaInvalid:
                decl_ok = False
            self.assertEqual(decl_ok, hand_ok, f"11-input diff mismatch on literature-page@2 for {params!r}")
        self.assertEqual(capability_contract.project_parameter_specs(lit_man_decl)["action"], {"type": "str", "required": True, "choices": ["next", "replay"], "description": "Pagination action"})
        # Real offline replay using publication-discovery 1.1.0 + scholarly-sources 1.0.0 + scholarly-pages 1.1.0 (network disabled; old pages 1.0.0 rejected by digest!)
        pub_script = pub_dir / "methods/publications.py"
        sources_script = installed_dir / "org.gx.scholarly-sources/1.0.0/methods/scholarly.py"
        pages_v110 = installed_dir / "org.gx.scholarly-pages/1.1.0/methods/windows.py"
        pages_v100 = installed_dir / "org.gx.scholarly-pages/1.0.0/methods/windows.py"
        wrapper = runpy.run_path(str(pub_script))
        base_reader = wrapper["load_reader"](sources_script, wrapper["SOURCES_SHA"])
        pages_reader = wrapper["load_reader"](pages_v110, wrapper["PAGES_SHA"])
        with self.assertRaisesRegex(ValueError, "differs from its pinned version"):
            wrapper["load_reader"](pages_v100, wrapper["PAGES_SHA"])
        bodies = ({"hitCount": 0, "resultList": {}}, {"message": {"items": [], "total-results": 0}})
        query_str = "rain gauges"
        snap_calls = []
        for (provider, url), body in zip(base_reader["search_urls"](query_str).items(), bodies, strict=True):
            raw_b = json.dumps(body).encode("utf-8")
            snap_calls.append(dict(
                provider=provider, url=pages_reader["page_url"](url, "*"), cursor="*", page=1,
                offset=0, retrieved_at="2026-11-27T00:00:00Z", sha256=hashlib.sha256(raw_b).hexdigest(),
                raw_b64=base64.b64encode(raw_b).decode("ascii"),
            ))
        snapshot_doc = dict(schema=pages_reader["SNAPSHOT"], query=query_str, calls=snap_calls)
        def _forbid_net(url):
            self.fail("Offline replay attempted network call: " + url)
        cand_mem, replay_mem = pages_reader["discover"](base_reader, snapshot_doc, query_str, "replay", download=_forbid_net)
        self.assertEqual(replay_mem, snapshot_doc)
        self.assertEqual(cand_mem["unique_count"], 0)
        self.assertEqual([s["coverage"] for s in cand_mem["sources"]], ["exhausted", "exhausted"])
        # Also execute the real CLI publications.py page --action replay in a subprocess with network blocked!
        with tempfile.TemporaryDirectory(prefix="gx_s15_lit_replay_") as lit_tmp:
            lt = Path(lit_tmp)
            snap_p = lt / "snapshot.json"
            out_p = lt / "out"
            out_p.mkdir()
            snap_p.write_text(json.dumps(snapshot_doc), encoding="utf-8")
            cli_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1"}
            replay_res = subprocess.run(
                [sys.executable, "-B", str(pub_script), "page", "--base", str(sources_script), "--pages", str(pages_v110),
                 "--source", str(snap_p), "--out", str(out_p), "--action", "replay"],
                env=cli_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(replay_res.returncode, 0, f"publications.py page --action replay failed: {replay_res.stderr}")
            self.assertEqual(json.loads((out_p / "search-snapshot.json").read_text(encoding="utf-8")), snapshot_doc)
            self.assertEqual(json.loads((out_p / "candidates.json").read_text(encoding="utf-8")), cand_mem)

    def test_05_deterministic_three_layer_autonomy_and_step15_guardrails(self):
        """3A deterministic offline 3-layer acceptance:
        1) Same-run A->B->E + A->F (4 jobs) -> swap B to C(robust.json): stale port rejected (4 jobs), rebind -> 6 jobs, A/F untouched;
        2) Cross-run Study 2 slice reuse with different output name + @1 untouched;
        3) Draft rebind works on ordinary downstream, STILL blocked by named job output & evidence_gate even when spoofed;
        4) Step 15 frozen paths & functional gx_core LOC <= +60 (pre-dead-code checkpoint) & 0 .pyc."""
        fit_code = (
            "import json, os, sys; inp, out_dir = sys.argv[1:3]; d = json.loads(open(inp).read()); "
            "os.makedirs(out_dir, exist_ok=True); "
            "open(os.path.join(out_dir, 'fit.json'), 'w').write(json.dumps(dict(d, model='fit')))"
        )
        robust_code = (
            "import json, os, sys; inp, out_dir = sys.argv[1:3]; d = json.loads(open(inp).read()); "
            "os.makedirs(out_dir, exist_ok=True); "
            "open(os.path.join(out_dir, 'robust.json'), 'w').write(json.dumps(dict(d, model='robust')))"
        )
        with tempfile.TemporaryDirectory(prefix="gx_s15_3layer_") as tmp:
            td = Path(tmp)
            f_s1 = _write_telemetry(td / "s1.json", site_id="L1", m1=10.0)
            f_sp1 = _write_meter_spec(td / "sp1.json", site_id="L1")
            ws_s1_budget = {"job_submissions": 60, "worker_tasks": 120, "cpu_seconds": 3600,
                            "api_calls": 120, "tokens": 300000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4}
            run_s1_budget = {"job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
                             "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}
            with ResearchStudy(
                td / "ws_s1",
                spec_updates={
                    "project": "s15-3layer-s1",
                    "research_effort": "medium",
                    "workspace_budget": ws_s1_budget,
                    "run_budget": run_s1_budget,
                    "capabilities": [METER_INGEST_V2, METER_BALANCE_V2, METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [{"path": str(f_s1), "role": "raw_telemetry"}, {"path": str(f_sp1), "role": "meter_spec"}],
                },
            ) as s1:
                raw1, sp1 = s1.materials[0], s1.materials[1]
                cap_b, _ = _grant_custom_cap(
                    s1.conn, s1.run_id, cap_id="meter-fit-model",
                    argv=["{env.python}", "-I", "-B", "-c", fit_code, "{in.series}", "{out.dir}"],
                    outputs=[{"name": "fit.json", "kind": "file:json_report", "required": True, "nature": "analysis"}],
                    applicable_domain={"gx.method_contract/1": {"parameter_specs": {}}},
                )
                cap_c, _ = _grant_custom_cap(
                    s1.conn, s1.run_id, cap_id="meter-robust-model",
                    argv=["{env.python}", "-I", "-B", "-c", robust_code, "{in.series}", "{out.dir}"],
                    outputs=[{"name": "robust.json", "kind": "file:json_report", "required": True, "nature": "analysis"}],
                    applicable_domain={"gx.method_contract/1": {"parameter_specs": {}}},
                )
                # Layer 1: A -> B(fit.json) -> E and A -> F (4 formal jobs)
                d1 = s1.call(s1.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run A->B->E and A->F (4 jobs).",
                    "ops": [
                        _make_branch("b_l1", budget_jobs=12),
                        {"op": "add_node", "branch": "local:b_l1", "node": "local:A", "capability": METER_INGEST_V2,
                         "inputs": [{"role": "raw_telemetry", "ref": raw1}], "parameters": {}, "question": "Step A."},
                        {"op": "add_node", "branch": "local:b_l1", "node": "local:B", "capability": cap_b,
                         "inputs": [{"role": "series", "ref": "local:A", "output": "telemetry_series.json"}], "depends_on": ["local:A"],
                         "parameters": {}, "question": "Step B (fit.json)."},
                        {"op": "add_node", "branch": "local:b_l1", "node": "local:E", "capability": METER_BALANCE_V2,
                         "inputs": [{"role": "telemetry_series", "ref": "local:B", "output": "fit.json"}, {"role": "meter_spec", "ref": sp1}],
                         "depends_on": ["local:B"], "parameters": {}, "question": "Step E from B."},
                        {"op": "add_node", "branch": "local:b_l1", "node": "local:F", "capability": METER_BALANCE_V2,
                         "inputs": [{"role": "telemetry_series", "ref": "local:A", "output": "telemetry_series.json"}, {"role": "meter_spec", "ref": sp1}],
                         "depends_on": ["local:A"], "parameters": {}, "question": "Step F from A."},
                    ],
                }}, "l1-4jobs")
                for lk in ("local:A", "local:B", "local:E", "local:F"):
                    self.assertEqual(s1.settle(d1["aliases"][lk])["status"], "SUCCEEDED")
                self.assertEqual(s1.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s1.run_id,)).fetchone()[0], 4)
                a_snap = dict(s1.conn.execute("SELECT node_id, job_id, result_ref FROM v6_nodes WHERE node_id=?", (d1["aliases"]["local:A"],)).fetchone())
                f_snap = dict(s1.conn.execute("SELECT node_id, job_id, result_ref FROM v6_nodes WHERE node_id=?", (d1["aliases"]["local:F"],)).fetchone())

                # Swap B -> C(robust.json): stale port fit.json MUST be rejected and job count stays 4!
                lead1 = s1.next_actor("run")
                with self.assertRaises(SchemaInvalid):
                    s1.call(lead1, v6_native.DECIDE, {"decision": {
                        "rationale": "Wrongly keep stale fit.json port on C.",
                        "ops": [
                            {"op": "add_node", "branch": d1["aliases"]["local:b_l1"], "node": "local:C_bad", "capability": cap_c,
                             "inputs": [{"role": "series", "ref": d1["aliases"]["local:A"], "output": "telemetry_series.json"}],
                             "depends_on": [d1["aliases"]["local:A"]], "parameters": {}, "question": "Step C."},
                            {"op": "add_node", "branch": d1["aliases"]["local:b_l1"], "node": "local:E_bad", "capability": METER_BALANCE_V2,
                             "inputs": [{"role": "telemetry_series", "ref": "local:C_bad", "output": "fit.json"}, {"role": "meter_spec", "ref": sp1}],
                             "depends_on": ["local:C_bad"], "parameters": {}, "question": "Stale port E."},
                        ],
                    }}, "l1-stale-port")
                self.assertEqual(s1.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s1.run_id,)).fetchone()[0], 4)

                # Rebind to C's robust.json -> settles with EXACTLY 6 jobs, A & F (node_id, job_id, result_ref) untouched!
                d_rebind = s1.call(lead1, v6_native.DECIDE, {"decision": {
                    "rationale": "Swap B->C and rebind E' to robust.json.",
                    "ops": [
                        {"op": "add_node", "branch": d1["aliases"]["local:b_l1"], "node": "local:C", "capability": cap_c,
                         "inputs": [{"role": "series", "ref": d1["aliases"]["local:A"], "output": "telemetry_series.json"}],
                         "depends_on": [d1["aliases"]["local:A"]], "parameters": {}, "question": "Step C robust."},
                        {"op": "add_node", "branch": d1["aliases"]["local:b_l1"], "node": "local:E2", "capability": METER_BALANCE_V2,
                         "inputs": [{"role": "telemetry_series", "ref": "local:C", "output": "robust.json"}, {"role": "meter_spec", "ref": sp1}],
                         "depends_on": ["local:C"], "parameters": {}, "question": "Step E2 from C robust.json."},
                    ],
                }}, "l1-rebind")
                self.assertEqual(s1.settle(d_rebind["aliases"]["local:C"])["status"], "SUCCEEDED")
                self.assertEqual(s1.settle(d_rebind["aliases"]["local:E2"])["status"], "SUCCEEDED")
                self.assertEqual(s1.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s1.run_id,)).fetchone()[0], 6)
                self.assertEqual(dict(s1.conn.execute("SELECT node_id, job_id, result_ref FROM v6_nodes WHERE node_id=?", (d1["aliases"]["local:A"],)).fetchone()), a_snap)
                self.assertEqual(dict(s1.conn.execute("SELECT node_id, job_id, result_ref FROM v6_nodes WHERE node_id=?", (d1["aliases"]["local:F"],)).fetchone()), f_snap)

                # Save @2 recipe A->F (direct meter-v2 pipeline) AND export a real gx-p0 draft for Study 2!
                rec_v2 = v6_recipes.save(s1.conn, s1.run_id, {
                    "recipe_id": "meter-v2-reuse", "version": "1", "title": "Meter v2 reuse",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "A", "node_id": d1["aliases"]["local:A"]}, {"slot": "F", "node_id": d1["aliases"]["local:F"]}],
                    "inputs": [{"name": "raw", "artifact_ref": raw1}, {"name": "spec", "artifact_ref": sp1}],
                })
                exp_v2 = recipe_archive.export(s1.conn, rec_v2["reference"])
                lead_cl = s1.next_actor("run")
                a1_res_ref = s1.conn.execute("SELECT result_ref FROM v6_nodes WHERE node_id=?", (d1["aliases"]["local:A"],)).fetchone()[0]
                x_s1_draft = s1.call(lead_cl, python_transform.TOOL_NAME, {
                    "inputs": [a1_res_ref],
                    "output_filename": "telemetry_series.json",
                    "description": "Reusable draft copying telemetry_series.json for cross-run Layer 3 boundary check.",
                    "code": "open(OUTPUT_PATH, 'w').write(open(INPUTS[0]['path']).read())\n",
                    "operation_key": "s15-s1-exportable-draft",
                }, "s15-s1-draft")
                s1.call(lead_cl, v6_native.CLOSE, {
                    "conclusion": "Study 1 complete.",
                    "evidence_refs": [raw1, sp1, a1_res_ref, f_snap["result_ref"]],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                }, "s1-close")
                s1.advance()
                s1_run_id = s1.run_id

            # Export the Study 1 draft via real `gx-p0 draft export --out`!
            draft_file = td / "exports" / "s15_spoof_draft.json"
            exp_cli = subprocess.run(
                [sys.executable, "-B", str(REPO_ROOT / "bin/gx-p0"), "draft", "export",
                 "--state", str(td / "ws_s1/state"), "--run-id", s1_run_id,
                 "--artifact-ref", x_s1_draft["artifact_ref"], "--draft-id", "s15_spoof_draft",
                 "--out", str(draft_file)],
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{HARNESS_ROOT}:{REPO_ROOT}"},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(exp_cli.returncode, 0, f"gx-p0 draft export failed: {exp_cli.stderr}\n{exp_cli.stdout}")
            draft_grant_entry = json.loads(exp_cli.stdout)["grant_entry"]

            # Layer 2 & Layer 3: Study 2 cross-run slice reuse in ws_s2 + gx-p0 draft cross-run boundary in shared workspace ws_s1!
            f_s2 = _write_telemetry(td / "s2.json", site_id="L2", m1=30.0)
            f_sp2 = _write_meter_spec(td / "sp2.json", site_id="L2")
            with ResearchStudy(
                td / "ws_s2",
                spec_updates={
                    "project": "s15-3layer-s2",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_V2, METER_BALANCE_V2],
                    "input_files": [{"path": str(f_s2), "role": "raw_telemetry"}, {"path": str(f_sp2), "role": "meter_spec"}],
                },
            ) as s2:
                raw2, sp2 = s2.materials[0], s2.materials[1]
                recipe_archive.install(s2.conn, exp_v2, exp_v2["sha256"])
                cap_c2, _ = _grant_custom_cap(
                    s2.conn, s2.run_id, cap_id="meter-robust-model",
                    argv=["{env.python}", "-I", "-B", "-c", robust_code, "{in.series}", "{out.dir}"],
                    outputs=[{"name": "robust.json", "kind": "file:json_report", "required": True, "nature": "analysis"}],
                    applicable_domain={"gx.method_contract/1": {"parameter_specs": {}}},
                )
                det_r2 = s2.call(s2.lead, v62_native.QUERY, {"kind": "recipe", "reference": rec_v2["reference"]}, "r2-graph")
                self.assertIn("recipe_graph", det_r2)
                sl_f = s2.call(s2.lead, v62_native.QUERY, {"kind": "recipe", "reference": rec_v2["reference"], "slice_steps": ["F"]}, "r2-slice")
                self.assertTrue(sl_f["endorsement_stripped"])
                self.assertTrue(sl_f["add_node_templates"][0]["submittable"])
                # Run A -> C(robust.json), then adopt sliced F template rebound to C's robust.json (stale telemetry_series.json rejected!)
                d_s2a = s2.call(s2.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run Study 2 A and C(robust.json).",
                    "ops": [
                        _make_branch("b_s2", budget_jobs=12),
                        {"op": "add_node", "branch": "local:b_s2", "node": "local:A2", "capability": METER_INGEST_V2,
                         "inputs": [{"role": "raw_telemetry", "ref": raw2}], "parameters": {}, "question": "Study 2 ingest."},
                        {"op": "add_node", "branch": "local:b_s2", "node": "local:C2", "capability": cap_c2,
                         "inputs": [{"role": "series", "ref": "local:A2", "output": "telemetry_series.json"}],
                         "depends_on": ["local:A2"], "parameters": {}, "question": "Study 2 robust."},
                    ],
                }}, "s2-ac")
                self.assertEqual(s2.settle(d_s2a["aliases"]["local:A2"])["status"], "SUCCEEDED")
                c2_row = s2.settle(d_s2a["aliases"]["local:C2"])
                self.assertEqual(c2_row["status"], "SUCCEEDED")
                lead_s2 = s2.next_actor("run")
                # Stale output name rejected
                with self.assertRaises(SchemaInvalid):
                    s2.call(lead_s2, v6_native.DECIDE, {"decision": {
                        "rationale": "Stale telemetry_series.json port on C2.",
                        "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:F_bad",
                                 "capability": METER_BALANCE_V2,
                                 "inputs": [{"role": "telemetry_series", "ref": d_s2a["aliases"]["local:C2"], "output": "telemetry_series.json"},
                                            {"role": "meter_spec", "ref": sp2}],
                                 "depends_on": [d_s2a["aliases"]["local:C2"]], "parameters": {}, "question": "Bad port."}],
                    }}, "s2-bad-port")
                # Rebound to robust.json using slice template draft -> settles with Study 2 reading (30 + 32 = 62.0 kWh),
                # settled input manifest pinned to C2's robust.json & digest, and no old endorsement!
                draft_op = deepcopy(sl_f["add_node_templates"][0]["add_node_draft"])
                draft_op.update(
                    branch=d_s2a["aliases"]["local:b_s2"], node="local:F_s2",
                    inputs=[{"role": "telemetry_series", "ref": d_s2a["aliases"]["local:C2"], "output": "robust.json"},
                            {"role": "meter_spec", "ref": sp2}],
                    depends_on=[d_s2a["aliases"]["local:C2"]], question="Study 2 balance from robust.json.",
                )
                d_s2f = s2.call(lead_s2, v6_native.DECIDE, {"decision": {"rationale": "Adopt sliced @2 template rebound to robust.json.", "ops": [draft_op]}}, "s2-f")
                f_s2_row = s2.settle(d_s2f["aliases"]["local:F_s2"])
                self.assertAlmostEqual(ArtifactService(s2.conn).read_json(f_s2_row["result_ref"])["main_meter_kwh"], 62.0)
                f_s2_spec = json.loads(s2.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (d_s2f["aliases"]["local:F_s2"],)).fetchone()[0])
                self.assertNotIn("recipe_decision", f_s2_spec)
                # Verify F_s2's settled job input manifest points specifically to C2's robust.json artifact_ref & sha256!
                c2_art = s2.conn.execute("SELECT artifact_ref, sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?", (s2.run_id, c2_row["result_ref"])).fetchone()
                f_s2_im_ref = s2.conn.execute("SELECT input_manifest_ref FROM jobs WHERE job_id=?", (f_s2_row["job_id"],)).fetchone()[0]
                f_s2_im = ArtifactService(s2.conn).read_json(f_s2_im_ref)
                tel_in = next(e for e in f_s2_im["entries"] if e["role"] == "telemetry_series")
                self.assertEqual(tel_in["artifact_ref"], c2_art["artifact_ref"])
                self.assertEqual(tel_in["sha256"], c2_art["sha256"])
                self.assertTrue(tel_in["rel_path"].endswith("robust.json"), tel_in)

                # Layer 3a: direct gx_python_transform spoofed filename boundary in ws_s2
                lead_s3 = s2.next_actor("run")
                a2_res_ref = s2.conn.execute("SELECT result_ref FROM v6_nodes WHERE node_id=?", (d_s2a["aliases"]["local:A2"],)).fetchone()[0]
                x_res = s2.call(lead_s3, python_transform.TOOL_NAME, {
                    "inputs": [a2_res_ref],
                    "output_filename": "telemetry_series.json",
                    "description": "Spoofed telemetry_series.json derived_transform for boundary check.",
                    "code": f"open(OUTPUT_PATH, 'w').write(open(INPUT_MAP[{a2_res_ref!r}]).read())\n",
                    "operation_key": "s15-spoof-xform",
                }, "s15-spoof-xform")
                d_ord = s2.call(lead_s3, v6_native.DECIDE, {"decision": {
                    "rationale": "Bind derived_transform to ordinary downstream balance node.",
                    "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:E_ord_xform",
                             "capability": METER_BALANCE_V2,
                             "inputs": [{"role": "telemetry_series", "ref": x_res["artifact_ref"]}, {"role": "meter_spec", "ref": sp2}],
                             "parameters": {}, "question": "Ordinary downstream from derived_transform."}],
                }}, "s2-ord-xform")
                ord_nid = d_ord["aliases"]["local:E_ord_xform"]
                self.assertEqual(s2.settle(ord_nid)["status"], "SUCCEEDED")
                lead_b3 = s2.next_actor("run")
                with self.assertRaises(SchemaInvalid):
                    s2.call(lead_b3, v6_native.DECIDE, {"decision": {
                        "rationale": "Attempt named job output binding on spoofed derived_transform.",
                        "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:E_bad_xform",
                                 "capability": METER_BALANCE_V2,
                                 "inputs": [{"role": "telemetry_series", "ref": x_res["artifact_ref"], "output": "telemetry_series.json"},
                                            {"role": "meter_spec", "ref": sp2}],
                                 "parameters": {}, "question": "Named job output on derived_transform must fail."}],
                    }}, "s2-bad-named-xform")
                with self.assertRaises(HoldActive) as ha_prod:
                    v62_evidence._observation(
                        s2.conn, s2.run_id,
                        {"producer_node": x_res["artifact_ref"], "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": raw2, "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        ord_nid,
                    )
                self.assertEqual(ha_prod.exception.details.get("condition"), "producer is missing")
                with self.assertRaises(HoldActive) as ha_src:
                    v62_evidence._observation(
                        s2.conn, s2.run_id,
                        {"producer_node": d_s2a["aliases"]["local:A2"], "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": x_res["artifact_ref"], "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        ord_nid,
                    )
                self.assertEqual(ha_src.exception.details.get("condition"), "named output lacks the measured source")
                # Formal producer A2 + measured raw2 passes evidence_gate cleanly!
                d_gate = s2.call(lead_b3, v6_native.DECIDE, {"decision": {
                    "rationale": "Wire evidence_gate to formal producer A2 and measured raw2.",
                    "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:E_gated",
                             "capability": METER_BALANCE_V2,
                             "inputs": [{"role": "telemetry_series", "ref": d_s2a["aliases"]["local:A2"], "output": "telemetry_series.json"},
                                        {"role": "meter_spec", "ref": sp2}],
                             "depends_on": [d_s2a["aliases"]["local:A2"]], "parameters": {}, "question": "Gated balance.",
                             "evidence_gate": {"producer_node": d_s2a["aliases"]["local:A2"], "producer_version": 1,
                                               "output_name": "telemetry_series.json", "source_ref": raw2,
                                               "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False}}],
                }}, "s2-gated-ok")
                self.assertEqual(s2.settle(d_gate["aliases"]["local:E_gated"])["status"], "SUCCEEDED")

            # Layer 3b: Real `gx-p0 draft` cross-run artifact in shared workspace ws_s1 -> EXACT same 3-part boundary!
            class _SecondRunStudy(ResearchStudy):
                def _start_goal(self):
                    cfg_p = self.directory / "goal_run2.json"
                    cfg_p.write_text(json.dumps({"run_budget": run_s1_budget, "workspace_budget": ws_s1_budget,
                                                 "turn_token_budget": 1000, **self.spec_updates}))
                    res = subprocess.run(
                        [sys.executable, "-B", str(REPO_ROOT / "bin/gx-p0"), "research", "--state", str(self.state),
                         "--goal", "What can be concluded from the provided public archives?",
                         "--goal-config", str(cfg_p), "--run-key", "s15-3layer-draft-run2", "--timeout", "0.001"],
                        env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"},
                        text=True, capture_output=True, timeout=30,
                    )
                    if res.returncode not in {0, 75} or json.loads(res.stdout).get("goal_status") != "OPEN":
                        raise AssertionError(f"research run2 failed ({res.returncode}): {res.stderr} {res.stdout}")
                    self._run2_id = json.loads(res.stdout)["run_id"]

                def __enter__(self):
                    from contextlib import closing
                    from types import SimpleNamespace
                    from gx_core.native_release import native_state
                    from gx_core.p0.roots import Roots
                    self.state = self.directory / "state"
                    self._start_goal()
                    self.stack.enter_context(native_state(self.state))
                    self.conn = self.stack.enter_context(closing(store.open_store(self.state / "gx.db")))
                    self.run_id = self._run2_id
                    info = self.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
                    self.materials = [f["artifact_ref"] for f in json.loads(info[0])["files"]]
                    self.stack.enter_context(patch("gx_core.p0.roots.tempfile.gettempdir", return_value=str(self.directory)))
                    self.roots = Roots(self.conn, run_id=self.run_id, cwd=self.state, token_budget=10)
                    self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
                    self.lead = self.next_actor("run")
                    return self

            with _SecondRunStudy(
                td / "ws_s1",
                spec_updates={
                    "project": "s15-3layer-s1",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_V2, METER_BALANCE_V2],
                    "input_files": [{"path": str(f_s2), "role": "raw_telemetry"}, {"path": str(f_sp2), "role": "meter_spec"}],
                    "project_drafts": [draft_grant_entry],
                },
            ) as sd2:
                raw_d2, sp_d2 = sd2.materials[0], sd2.materials[1]
                d_da = sd2.call(sd2.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Ingest telemetry in Study 2 draft-grant run.",
                    "ops": [
                        _make_branch("b_d2", budget_jobs=8),
                        {"op": "add_node", "branch": "local:b_d2", "node": "local:AD2", "capability": METER_INGEST_V2,
                         "inputs": [{"role": "raw_telemetry", "ref": raw_d2}], "parameters": {}, "question": "Ingest."},
                    ],
                }}, "sd2-a")
                ad2_res = sd2.settle(d_da["aliases"]["local:AD2"])
                self.assertEqual(ad2_res["status"], "SUCCEEDED")
                lead_d2 = sd2.next_actor("run")
                x_draft = sd2.call(lead_d2, python_transform.TOOL_NAME, {
                    "inputs": [ad2_res["result_ref"]],
                    "output_filename": "telemetry_series.json",
                    "description": "Execute cross-run gx-p0 draft s15_spoof_draft.",
                    "draft_ref": "s15_spoof_draft",
                    "operation_key": "s15-exec-granted-draft",
                }, "s15-exec-granted-draft")
                draft_art_ref = x_draft["artifact_ref"]
                # Ordinary downstream settles cleanly
                d_ord_dr = sd2.call(lead_d2, v6_native.DECIDE, {"decision": {
                    "rationale": "Bind gx-p0 draft artifact to ordinary downstream balance.",
                    "ops": [{"op": "add_node", "branch": d_da["aliases"]["local:b_d2"], "node": "local:E_ord_draft",
                             "capability": METER_BALANCE_V2,
                             "inputs": [{"role": "telemetry_series", "ref": draft_art_ref}, {"role": "meter_spec", "ref": sp_d2}],
                             "parameters": {}, "question": "Ordinary downstream from gx-p0 draft."}],
                }}, "sd2-ord-draft")
                ord_dr_nid = d_ord_dr["aliases"]["local:E_ord_draft"]
                self.assertEqual(sd2.settle(ord_dr_nid)["status"], "SUCCEEDED")
                lead_d3 = sd2.next_actor("run")
                # Named job output STILL rejected
                with self.assertRaises(SchemaInvalid):
                    sd2.call(lead_d3, v6_native.DECIDE, {"decision": {
                        "rationale": "Attempt named job output binding on gx-p0 draft artifact.",
                        "ops": [{"op": "add_node", "branch": d_da["aliases"]["local:b_d2"], "node": "local:E_bad_draft",
                                 "capability": METER_BALANCE_V2,
                                 "inputs": [{"role": "telemetry_series", "ref": draft_art_ref, "output": "telemetry_series.json"},
                                            {"role": "meter_spec", "ref": sp_d2}],
                                 "parameters": {}, "question": "Named job output on draft must fail."}],
                    }}, "sd2-bad-named-draft")
                # Evidence gate with REAL consumer node_id raises HoldActive with exact condition!
                with self.assertRaises(HoldActive) as ha_dp:
                    v62_evidence._observation(
                        sd2.conn, sd2.run_id,
                        {"producer_node": draft_art_ref, "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": raw_d2, "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        ord_dr_nid,
                    )
                self.assertEqual(ha_dp.exception.details.get("condition"), "producer is missing")
                with self.assertRaises(HoldActive) as ha_ds:
                    v62_evidence._observation(
                        sd2.conn, sd2.run_id,
                        {"producer_node": d_da["aliases"]["local:AD2"], "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": draft_art_ref, "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        ord_dr_nid,
                    )
                self.assertEqual(ha_ds.exception.details.get("condition"), "named output lacks the measured source")

        # 4) Step 15 hard guardrails: closed historical ledger (1b3c38eb..STEP15_FINAL_CODE_COMMIT / PRE_DEADCODE)
        #    kept distinct from live checks (v6_recipes.instantiate & 0 .pyc)!
        for frozen in (
            "gx-h/contracts",
            "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
            "gx-h/gx_core/persistence/schema.sql",
            "gx-h/gx_core/p0/capability_summary.py",
            "gx-h/gx_core/p0/v62_lead.py",
        ):
            self.assertEqual(_git("diff", f"{STEP15_BASE_COMMIT}..{STEP15_FINAL_CODE_COMMIT}", "--", frozen), "", f"Historical frozen path modified: {frozen}")
        # Historical pre-dead-code functional net LOC <= +60 in closed range STEP15_BASE_COMMIT..STEP15_PRE_DEADCODE_COMMIT
        ns = _git("diff", "--numstat", f"{STEP15_BASE_COMMIT}..{STEP15_PRE_DEADCODE_COMMIT}", "--", ":(glob)gx-h/gx_core/**/*.py")
        added = sum(int(p[0]) for line in ns.splitlines() if len(p := line.split("\t")) == 3 and p[0].isdigit())
        deleted = sum(int(p[1]) for line in ns.splitlines() if len(p := line.split("\t")) == 3 and p[1].isdigit())
        self.assertLessEqual(added - deleted, 60, f"Pre-dead-code gx_core functional net +{added}/-{deleted} = {added - deleted} > +60")
        # Historical Step 15 closed-range check for v6_recipes.instantiate (Phase 5 intentionally extends instantiate)
        base_rec = _git("show", f"{STEP15_BASE_COMMIT}:gx-h/gx_core/p0/v6_recipes.py")
        end_rec = _git("show", f"{STEP15_FINAL_CODE_COMMIT}:gx-h/gx_core/p0/v6_recipes.py")
        self.assertEqual(_func_source(end_rec, "instantiate"), _func_source(base_rec, "instantiate"))
        self.assertEqual(list((HARNESS_ROOT / "plugins/installed").rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
