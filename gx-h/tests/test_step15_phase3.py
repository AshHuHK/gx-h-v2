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

from gx_core.capabilities import registry, shipped
from gx_core.context import Ctx, Principal
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.persistence import store
from gx_core.p0 import prerequisites, python_transform, recipe_archive, recipe_stages, v6_native, v6_recipes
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


if __name__ == "__main__":
    unittest.main()
