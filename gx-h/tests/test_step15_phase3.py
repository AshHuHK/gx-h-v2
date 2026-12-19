"""Step 15 (Phase 3) acceptance tests: thin contracts, nested recipe fix, prerequisite hints,
parameter_specs completeness & explicit {}, entry_action slice alignment, index v5,
3A.1 meter pilot, layered bool/parameterized controls, and deterministic 3-layer autonomy.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.persistence import store
from gx_core.p0 import recipe_archive, recipe_stages, v6_native, v6_recipes
from gx_core.artifacts.service import ArtifactService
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


if __name__ == "__main__":
    unittest.main()
