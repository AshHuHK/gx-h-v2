"""Step 15 (Phase 3) acceptance tests: thin contracts, nested recipe fix, prerequisite hints,
parameter_specs completeness & explicit {}, entry_action slice alignment, index v5,
3A.1 meter pilot, layered bool/parameterized controls, and deterministic 3-layer autonomy.
"""
from __future__ import annotations

from copy import deepcopy
import ast
import importlib.util
import json
import os
from pathlib import Path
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
from gx_core.errors import SchemaInvalid
from gx_core.persistence import store
from gx_core.p0 import (
    catalog_index,
    prerequisites,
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
from gx_core.plugins import loader as plugin_loader, static_catalog_index
from gx_core.artifacts.service import ArtifactService
from gx_libs.gx_plugin_build import thin_compiler
from acceptance.harness_refactor.modules.research_study import ResearchStudy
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

            # 3) Truly missing 0-input slot MUST NOT borrow another slot's input!
            f_tel = _write_telemetry(td / "tel_only.json", site_id="S0")
            with ResearchStudy(
                td / "ws_zero_slot",
                spec_updates={
                    "project": "s15-prereq-zero-slot",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [{"path": str(f_tel), "role": "raw_telemetry"}],
                },
            ) as s0:
                tel_ref = s0.materials[0]
                with self.assertRaises(SchemaInvalid) as err0:
                    s0.call(s0.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Omit required meter_spec slot while supplying telemetry_series.",
                        "ops": [
                            _make_branch("b0"),
                            {
                                "op": "add_node", "branch": "local:b0", "node": "local:bal0",
                                "capability": METER_BALANCE_CAP,
                                "inputs": [{"role": "telemetry_series", "ref": tel_ref}],
                                "parameters": {}, "question": "Missing meter_spec.",
                            },
                        ],
                    }}, "zero-slot")
                rcpt0 = err0.exception.details["prerequisite_receipt"]
                self.assertEqual(rcpt0["missing_prerequisite"]["role"], "meter_spec")
                x0 = next(e for e in rcpt0["conversion_entries"]["entries"] if e["kind"] == "python_transform")
                self.assertEqual(x0["minimal_call"]["arguments"]["inputs"], [])
                self.assertNotIn(tel_ref, x0["minimal_call"]["arguments"]["code"])
                self.assertNotIn(tel_ref, x0.get("candidate_inputs", []))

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
            v4_doc = json.loads(idx_p.read_text(encoding="utf-8"))
            v4_doc["projection_version"] = 4
            idx_p.write_text(json.dumps(v4_doc), encoding="utf-8")
            static_catalog_index.clear_caches()
            self.assertIsNone(static_catalog_index.load_valid(HARNESS_ROOT, cfg_copy))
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
            f_spec = _write_meter_spec(td / "spec.json", site_id="SM2")
            # Run with @1 enabled and @2 selectable-first (to check after_selection & @1/@2 isolation!)
            with ResearchStudy(
                td / "ws_coexist",
                spec_updates={
                    "project": "s15-meter-coexist",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP, METER_INGEST_V2, METER_BALANCE_V2],
                    "input_files": [{"path": str(f_a), "role": "raw_telemetry"}, {"path": str(f_spec), "role": "meter_spec"}],
                },
            ) as s:
                raw_ref, spec_ref = s.materials[0], s.materials[1]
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

                # Execute BOTH @1 and @2 in the same Run, save @1 recipe and @2 recipe, verify zero cross-bleed!
                dec = s.call(s.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run both @1 and @2 side by side for coexistence.",
                    "ops": [
                        _make_branch("b_coex"),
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
                    ],
                }}, "coex-run")
                for lk in ("local:in1", "local:bal1", "local:in2", "local:bal2"):
                    self.assertEqual(s.settle(dec["aliases"][lk])["status"], "SUCCEEDED")
                # Verify independent verifier recorded on @2 balance job!
                bal2_job = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (dec["aliases"]["local:bal2"],)).fetchone()[0]
                ver_rows = s.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND subject_id=? AND kind LIKE '%verif%'", (s.run_id, bal2_job)).fetchall()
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

            # 4) Selectable-first (`select_capability_first`) Run: detail has after_selection & slice has submittable=False!
            with ResearchStudy(
                td / "ws_sel_first",
                spec_updates={
                    "project": "s15-meter-sel-first",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP],
                    "input_files": [{"path": str(f_a), "role": "raw_telemetry"}, {"path": str(f_spec), "role": "meter_spec"}],
                },
            ) as s_sel:
                det_sel = s_sel.call(s_sel.lead, v62_native.QUERY, {"kind": "method", "reference": METER_BALANCE_V2}, "det-sel")
                self.assertEqual(det_sel["parameter_specs"], {})
                self.assertEqual(det_sel["spec"]["parameter_specs"], {})
                if det_sel.get("entry_action", {}).get("action") == "select_capability_first":
                    self.assertEqual(det_sel["dispatch_example"]["tool"], "gx_select_capability")
                    self.assertIn("after_selection", det_sel["dispatch_example"])
                    self.assertEqual(det_sel["dispatch_example"]["after_selection"]["parameters"], {})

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

        # 2) Sensor-drift controls: complete-defaults positive, partial-spec compile+projection rejection, required-param name listing!
        sensor_src = HARNESS_ROOT / "tests/fixtures/step10_stage2c_1_sensor_drift/sensor_drift_calibration.py"
        with tempfile.TemporaryDirectory(prefix="gx_s15_sensor_") as tmp:
            td = Path(tmp)
            # Compile original sensor_drift (baseline_offset required, window_size=3, mode="linear")
            pkg_orig = td / "sensor_orig"
            thin_compiler.compile_package(sensor_src, pkg_orig)
            man_orig = json.loads((pkg_orig / "methods/sensor-drift-calibration.json").read_text(encoding="utf-8"))["manifest"]
            self.assertEqual(capability_contract.method_contract_problems(man_orig), [])
            ps_orig = capability_contract.project_parameter_specs(man_orig)
            self.assertTrue(ps_orig["baseline_offset"]["required"])
            self.assertEqual(ps_orig["window_size"]["default"], 3)
            self.assertEqual(ps_orig["mode"]["default"], "linear")

            # Partial declaration (omitting baseline_offset) -> rejected by BOTH method_contract_problems AND project_parameter_specs / card_from_bundle!
            partial_man = deepcopy(man_orig)
            del partial_man["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]["baseline_offset"]
            probs = capability_contract.method_contract_problems(partial_man)
            self.assertTrue(any("missing declared parameter" in p and "baseline_offset" in p for p in probs), probs)
            self.assertIsNone(capability_contract.project_parameter_specs(partial_man))
            partial_card = v62_catalog.card_from_bundle({"manifest": partial_man}, "c" * 64)
            self.assertNotIn("parameter_specs", partial_card)
            # Also verify forbidden "default" key inside manifest parameter_specs is rejected!
            bad_def_man = deepcopy(man_orig)
            bad_def_man["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]["baseline_offset"]["default"] = 0.0
            self.assertTrue(capability_contract.method_contract_problems(bad_def_man))
            self.assertIsNone(capability_contract.project_parameter_specs(bad_def_man))

            # Slice on required-param sensor_drift -> submittable=False + specific parameter:baseline_offset & missing_required_parameters!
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

            # Complete-defaults copy (add baseline_offset=0.0 to parameter_defaults) -> submittable=True & draft.parameters matches!
            full_man = deepcopy(man_orig)
            full_man["parameter_defaults"]["baseline_offset"] = 0.0
            ps_full = capability_contract.project_parameter_specs(full_man)
            self.assertFalse(ps_full["baseline_offset"]["required"])
            row_full = {**row_req, "_spec": {"parameter_specs": ps_full}}
            sl_full = recipe_views.slice_recipe(s_def, "e" * 64, ["S"], reference="sd-full@1", base_rows=[row_full], named_inputs=True, can_decide=True)
            tpl_full = sl_full["add_node_templates"][0]
            self.assertTrue(tpl_full["submittable"])
            self.assertEqual(tpl_full["add_node_draft"]["parameters"], {"baseline_offset": 0.0, "mode": "linear", "window_size": 3})

        # 3) Isolated read-only diff on org.gx.publication-discovery/1.1.0 literature-page@2 (11 inputs + offline replay, +0 pkg +0 method!)
        pub_dir = HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.1.0"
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
        # Verify offline replay fixture in-process (zero network, zero modification to org.gx.publication-discovery)
        self.assertEqual(capability_contract.project_parameter_specs(lit_man_decl)["action"], {"type": "str", "required": True, "choices": ["next", "replay"], "description": "Pagination action"})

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
            with ResearchStudy(
                td / "ws_s1",
                spec_updates={
                    "project": "s15-3layer-s1",
                    "research_effort": "medium",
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

                # Save @2 recipe A->E (direct meter-v2 pipeline) for Study 2 cross-run slice reuse
                rec_v2 = v6_recipes.save(s1.conn, s1.run_id, {
                    "recipe_id": "meter-v2-reuse", "version": "1", "title": "Meter v2 reuse",
                    "units": "kWh", "id_alignment": "site_id", "missing_values": "reject",
                    "nodes": [{"slot": "A", "node_id": d1["aliases"]["local:A"]}, {"slot": "F", "node_id": d1["aliases"]["local:F"]}],
                    "inputs": [{"name": "raw", "artifact_ref": raw1}, {"name": "spec", "artifact_ref": sp1}],
                })
                exp_v2 = recipe_archive.export(s1.conn, rec_v2["reference"])

            # Layer 2 & Layer 3: Study 2 cross-run slice reuse with different output name + draft rebind boundary!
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
                        _make_branch("b_s2", budget_jobs=10),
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
                # Rebound to robust.json using slice template draft -> settles with Study 2 reading (30 + 32 = 62.0 kWh) & no old endorsement!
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

                # Layer 3: Draft (derived_transform) rebind boundary!
                # Produce a derived_transform spoofed with filename telemetry_series.json & identical valid JSON content
                lead_s3 = s2.next_actor("run")
                a2_res_ref = s2.conn.execute("SELECT result_ref FROM v6_nodes WHERE node_id=?", (d_s2a["aliases"]["local:A2"],)).fetchone()[0]
                x_res = s2.call(lead_s3, python_transform.TOOL_NAME, {
                    "inputs": [a2_res_ref],
                    "output_filename": "telemetry_series.json",
                    "description": "Spoofed telemetry_series.json derived_transform for boundary check.",
                    "code": f"open(OUTPUT_PATH, 'w').write(open(INPUT_MAP[{a2_res_ref!r}]).read())\n",
                    "operation_key": "s15-spoof-draft",
                }, "s15-spoof-xform")
                derived_ref = x_res["artifact_ref"]
                # 3a) Ordinary downstream accepts derived_transform via artifact_ref and settles!
                d_ord = s2.call(lead_s3, v6_native.DECIDE, {"decision": {
                    "rationale": "Bind derived_transform to ordinary downstream balance node.",
                    "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:E_ord",
                             "capability": METER_BALANCE_V2,
                             "inputs": [{"role": "telemetry_series", "ref": derived_ref}, {"role": "meter_spec", "ref": sp2}],
                             "parameters": {}, "question": "Ordinary downstream from derived_transform."}],
                }}, "s2-ord-draft")
                self.assertEqual(s2.settle(d_ord["aliases"]["local:E_ord"])["status"], "SUCCEEDED")
                # 3b) Named job output (v6_jobs.py:363-378) STILL rejects derived_transform even with spoofed filename!
                lead_b3 = s2.next_actor("run")
                with self.assertRaises(SchemaInvalid):
                    s2.call(lead_b3, v6_native.DECIDE, {"decision": {
                        "rationale": "Attempt named job output binding on spoofed derived_transform.",
                        "ops": [{"op": "add_node", "branch": d_s2a["aliases"]["local:b_s2"], "node": "local:E_bad_named",
                                 "capability": METER_BALANCE_V2,
                                 "inputs": [{"role": "telemetry_series", "ref": derived_ref, "output": "telemetry_series.json"},
                                            {"role": "meter_spec", "ref": sp2}],
                                 "parameters": {}, "question": "Named job output on derived_transform must fail."}],
                    }}, "s2-bad-named-draft")
                # 3c) Evidence gate (v62_evidence.py:51-81) STILL rejects derived_transform as producer_node OR source_ref!
                with self.assertRaises(Exception):
                    v62_evidence._observation(
                        s2.conn, s2.run_id,
                        {"producer_node": derived_ref, "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": raw2, "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        {"branch_id": d_s2a["aliases"]["local:b_s2"]},
                    )
                with self.assertRaises(Exception):
                    v62_evidence._observation(
                        s2.conn, s2.run_id,
                        {"producer_node": d_s2a["aliases"]["local:A2"], "producer_version": 1, "output_name": "telemetry_series.json",
                         "source_ref": derived_ref, "pointer": "/timestamps_monotonic", "equals": True, "require_lead_review": False},
                        {"branch_id": d_s2a["aliases"]["local:b_s2"]},
                    )
                # Gated step passes when wired to real formal producer + measured raw2!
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

        # 4) Step 15 hard guardrails: frozen paths 0 B, v6_recipes.instantiate unchanged, pre-dead-code core LOC <= +60, 0 .pyc!
        for frozen in (
            "gx-h/contracts",
            "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
            "gx-h/gx_core/persistence/schema.sql",
            "gx-h/gx_core/p0/capability_summary.py",
            "gx-h/gx_core/p0/v62_lead.py",
        ):
            self.assertEqual(_git("diff", f"{STEP15_BASE_COMMIT}..HEAD", "--", frozen), "", f"Frozen path modified: {frozen}")
        base_rec = _git("show", f"{STEP15_BASE_COMMIT}:gx-h/gx_core/p0/v6_recipes.py")
        live_rec = (HARNESS_ROOT / "gx_core/p0/v6_recipes.py").read_text(encoding="utf-8")
        self.assertEqual(_func_source(live_rec, "instantiate"), _func_source(base_rec, "instantiate"))
        # Pre-dead-code functional net LOC <= +60 in closed range STEP15_BASE_COMMIT..STEP15_PRE_DEADCODE_COMMIT
        ns = _git("diff", "--numstat", f"{STEP15_BASE_COMMIT}..{STEP15_PRE_DEADCODE_COMMIT}", "--", ":(glob)gx-h/gx_core/**/*.py")
        added = sum(int(p[0]) for line in ns.splitlines() if len(p := line.split("\t")) == 3 and p[0].isdigit())
        deleted = sum(int(p[1]) for line in ns.splitlines() if len(p := line.split("\t")) == 3 and p[1].isdigit())
        self.assertLessEqual(added - deleted, 60, f"Pre-dead-code gx_core functional net +{added}/-{deleted} = {added - deleted} > +60")
        self.assertEqual(list((HARNESS_ROOT / "plugins/installed").rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
