"""Acceptance tests for GX-ARCH-UNIFY Step 3 · Batch 2.

Verifies:
1. All installed methods compile cleanly via ONE MethodContract shared by catalog,
   dispatch, and bind (0/230 catalog-vs-dispatch drift, zero hooks.describe calls in
   catalog/dispatch, Claude G-225 empirical validate/bind parity including
   rosetta-interface-filter@2 vs @3/@4 and enzyme-epistasis-review@1..5).
2. Codex G-218 live dispatch counterexample (a=X, c=X with b default_from:a):
   c stays explicit and is never dropped by value-counting heuristics.
3. G-211 grouped {inputs.json} order preservation end-to-end:
   dispatch -> staging -> launch_plan (both legacy JSON object bytes AND
   ordered_array format) -> gx_save_recipe -> gx_instantiate_recipe -> job reuse.
4. Swap method B -> C keeping A & rejecting D, plus swap-readings changes delegation
   on a non-biology multi-station sensor study.
5. seat_routing.build_pinned_handoff_header isolation (both sides), goal_version,
   monotonic through_cursor <= H, and per-section complete-basis trimming (zero B leak).
6. Hard-deletion invariants (old duplicate heuristics permanently removed).
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import inspect
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.capabilities import manifest as manifest_mod
from gx_core.capabilities import shipped
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    catalog_index,
    fault_triage,
    harness_policy,
    schema as p0_schema,
    seat_routing,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_recipes,
    v624_operations,
)
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins
from gx_core.plugins import loader as plugin_loader
from gx_core.plugins.catalog import Catalog
from tests import test_v62_outputs as series
from tests import test_v6_named_ports as graph_helper
from tests.test_v6_decisions import bind_native_fixture, branch, draft


def _start_custom_plugin_goal(
    testcase: unittest.TestCase,
    *,
    methods: list[dict],
    extra_files: dict[str, dict],
):
    """Build a real signed GX plugin package with custom methods and start a real Run."""
    tmp = Path(testcase.enterContext(tempfile.TemporaryDirectory()))
    pkg = shutil.copytree(series.FIXTURE, tmp / "plugin")
    base_doc = json.loads((pkg / "series.json").read_bytes())
    base_doc["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
    (pkg / "series.json").write_text(json.dumps(base_doc), encoding="utf-8")

    plugin_json_path = pkg / "gx_plugin.json"
    plugin_meta = json.loads(plugin_json_path.read_bytes())
    cap_refs = [series.METHOD]
    for spec in methods:
        cap_id = spec["cap_id"]
        version = spec.get("version", "1")
        cap_ref = f"{cap_id}@{version}"
        cap_refs.append(cap_ref)
        script_name = f"{cap_id.replace('-', '_')}.py"
        manifest_name = f"{cap_id.replace('-', '_')}.json"
        (pkg / script_name).write_text(spec["script_src"], encoding="utf-8")

        doc = deepcopy(base_doc)
        mdoc = doc["manifest"]
        mdoc["capability_id"] = cap_id
        mdoc["version"] = version
        mdoc["source"]["path"] = mdoc["source"]["path"].replace("measure.py", script_name)
        doc["entry_script"] = script_name
        argv = list(mdoc["entry"]["argv_template"])
        # Keep {python} + script path prefix, replace input/output args cleanly
        prefix = argv[: argv.index("{in.readings}")]
        mdoc["entry"]["argv_template"] = [*prefix, *spec["argv_args"]]
        mc_decl = {}
        if spec.get("entry_extra") and "inputs_json_format" in spec["entry_extra"]:
            mc_decl["inputs_json_format"] = spec["entry_extra"]["inputs_json_format"]
        if spec.get("input_slots"):
            mc_decl["input_slots"] = spec["input_slots"]
        if mc_decl:
            mdoc["applicable_domain"] = {"gx.method_contract/1": mc_decl}
        mdoc["outputs"] = spec["outputs"]
        (pkg / manifest_name).write_text(json.dumps(doc), encoding="utf-8")
        with (pkg / "plugin.py").open("a", encoding="utf-8") as handle:
            handle.write(f"    ctx.capabilities.add_manifest('{manifest_name}')\n")
        plugin_meta["extensions"].append({"id": cap_id, "contract": "capability", "version": "1.0"})

    plugin_json_path.write_text(json.dumps(plugin_meta), encoding="utf-8")
    testcase.enterContext(patch.object(series, "FIXTURE", pkg))

    file_specs = []
    for role, payload in extra_files.items():
        fp = tmp / f"{role}.json"
        fp.write_text(json.dumps(payload), encoding="utf-8")
        file_specs.append({"role": role, "path": str(fp)})

    db = testcase.enterContext(closing(store.open_store(tmp / "gx.db")))
    rid, default_ref = series.start_series_goal(
        testcase,
        db,
        tmp,
        extra_files=file_specs,
        extra_spec={"harness_policy": harness_policy.VERSION, "capabilities": cap_refs},
    )
    run_files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["files"]
    refs = {"readings": default_ref}
    for f in run_files:
        if f.get("role"):
            refs[f["role"]] = f["artifact_ref"]
    testcase.run = rid
    return db, rid, tmp, refs


class Batch2ContractParityTests(unittest.TestCase):
    """Verify catalog == dispatch == bind across ALL installed methods (0/230 drift)."""

    def test_all_installed_methods_catalog_dispatch_and_default_bind_parity(self):
        from adapters.scientific import legacy_slot_contracts

        root = Path(__file__).resolve().parents[1]
        wf_path = next(root.parent.rglob("workflow_packages.json"))
        cat = Catalog(root / "plugins" / "installed", wf_path, include_archived=True)
        packages = plugin_loader.bootstrap(cat.root, wf_path, cat.keys(), saved_digests=cat.archived_digests)

        installed = catalog_index._installed(root, wf_path.parent, (), include_archived=True)
        catalog_by_key = {(m["capability_version"], m.get("provider")): m for m in installed.methods}

        class _ProbeCtx:
            def __init__(self, refs):
                self.inputs = refs
                self.selected_slots = {}
                self.condition_inputs = {}
                self.matched_refs = set()
                self.published_refs = set()
                self._refs = set()

            def bind_slots(self, mapping):
                self.selected_slots.update(mapping)
                return mapping

        checked_methods = 0
        checked_bind_parity = 0
        for pkg in packages.plugins.values():
            provider = f"{pkg.pin.id}@{pkg.pin.version}"
            for cap, ref in goal_plugins._methods(pkg).items():
                if cap == ref:
                    continue
                hooks = pkg.contributions.goal_methods.get(cap)
                bundle = shipped._package_bundle(pkg, ref)
                mdoc = bundle["manifest"]
                p_sha = shipped.portable_digest(bundle)
                cat_row = catalog_by_key.get((cap, provider))
                self.assertIsNotNone(cat_row, f"Missing catalog row for {(cap, provider)}")
                checked_methods += 1

                # Verify hooks.describe() is NEVER consulted during contract compilation or dispatch!
                def _boom(_cap):
                    raise AssertionError(f"hooks.describe() must not be called for {cap}")

                probe_provider = (
                    SimpleNamespace(
                        bind=hooks.bind,
                        validate=hooks.validate,
                        describe=_boom,
                        science_contract=getattr(hooks, "science_contract", None),
                    )
                    if hooks
                    else None
                )
                scope_info = {
                    "enabled": {cap},
                    "selectable": {
                        cap: {
                            "provider": provider,
                            "provider_digest": pkg.pin.digest,
                            "digest": p_sha,
                        }
                    },
                }
                mc = v6_jobs.compiled_contract(
                    None,
                    None,
                    cap,
                    mdoc,
                    portable_sha256=p_sha,
                    provider=probe_provider,
                    scope_info=scope_info,
                )

                # 1) Catalog slot specs MUST match compiled contract 1-for-1 (0/230 drift)
                self.assertEqual(cat_row["input_slot_specs"], mc.catalog_slot_specs(), msg=(cap, provider))

                # 2) Dispatch normalization with ONLY catalog required slots MUST succeed
                req_roles = [s["role"] for s in cat_row["input_slot_specs"] if s["required"]]
                raw_min = {r: f"gxa_{r}" for r in req_roles}
                if mc.grouped_inputs is not None:
                    raw_min["input_A"] = "gxa_grouped_A"

                with patch.object(v624_operations, "_manifest_for_cap", return_value=mdoc), \
                     patch.object(v624_operations.goal_plugins, "method", return_value=probe_provider):
                    norm = v624_operations._normalize_named_inputs(
                        None,
                        None,
                        {"op": "add_node", "node": "local:n", "capability": cap, "inputs": raw_min},
                        0,
                        scope_info=scope_info,
                    )
                self.assertIsNotNone(norm, msg=(cap, provider))
                ordered_refs, _, req_named = norm
                self.assertEqual(req_named, raw_min, msg=(cap, provider))

                # 3) Omitting ANY required slot MUST fail with missing_input_role
                if req_roles:
                    dropped = dict(raw_min)
                    dropped.pop(req_roles[0])
                    with patch.object(v624_operations, "_manifest_for_cap", return_value=mdoc), \
                         patch.object(v624_operations.goal_plugins, "method", return_value=probe_provider), \
                         self.assertRaises(SchemaInvalid, msg=(cap, provider)) as miss_exc:
                        v624_operations._normalize_named_inputs(
                            None,
                            None,
                            {"op": "add_node", "node": "local:n", "capability": cap, "inputs": dropped},
                            0,
                            scope_info=scope_info,
                        )
                    self.assertEqual(miss_exc.exception.details.get("reason"), "missing_input_role", msg=(cap, provider))

                # 4) Claude G-225 empirical validate/bind parity for pinned default_from releases
                rules = legacy_slot_contracts.slot_rules_for(
                    cap,
                    provider=provider,
                    portable_sha256=p_sha,
                    provider_sha256=pkg.pin.digest,
                )
                if rules and all(r.default_from and not r.authorized_lookup for r in rules.values()):
                    params = manifest_mod.effective_parameters(mdoc, {})
                    ctx = _ProbeCtx(list(ordered_refs))
                    try:
                        if hooks.validate:
                            hooks.validate(ctx, cap, list(ordered_refs), dict(params), producers={})
                        bound_map, _ = hooks.bind(ctx, cap, list(ordered_refs), dict(params))
                    except (AttributeError, ValueError) as exc:
                        if any(tok in str(exc) for tok in ("read_bytes", "read_json", "matching_materials", "describe", "gx.catalytic_motif/1")):
                            continue
                        raise AssertionError(f"Default-param validate/bind failed for {(cap, provider)}: {exc}") from exc
                    checked_bind_parity += 1
                    for role, rule in rules.items():
                        self.assertEqual(
                            str(bound_map[role]),
                            raw_min[rule.default_from],
                            msg=f"{(cap, provider)} slot {role} should default_from {rule.default_from}",
                        )

        self.assertGreaterEqual(checked_methods, 200)
        self.assertGreaterEqual(checked_bind_parity, 30)

    def test_hard_deletions_old_heuristics_removed(self):
        # Red Line #5: duplicate heuristics must be gone, not merely bypassed.
        self.assertFalse(hasattr(v6_jobs, "_in_declared_order"))
        self.assertFalse(hasattr(v6_jobs, "_effective_bound_ports"))
        norm_src = inspect.getsource(v624_operations._normalize_named_inputs)
        self.assertNotIn("infer_role_from_artifact", norm_src)
        self.assertNotIn("required_governed_roles", norm_src)
        self.assertNotIn('endswith("_" + norm)', norm_src)
        # Positional list is NEVER mutated by _normalize_named_inputs
        res = v624_operations._normalize_named_inputs(
            None,
            None,
            {"op": "add_node", "capability": "macrocycle-stage1-filter@4", "inputs": ["gxa_a", "gxa_b", "gxa_c"]},
            0,
            working_plan_policy=True,
        )
        self.assertIsNone(res)


class Batch2LiveDispatchAndGroupedOrderTests(unittest.TestCase):
    """End-to-end SQLite Run execution for G-218, G-211 grouped order, and method swap."""

    def test_g218_live_dispatch_duplicate_ref_preserves_explicit_slot_c(self):
        db, rid, tmp, refs = _start_custom_plugin_goal(
            self,
            methods=[
                {
                    "cap_id": "demo-overlap",
                    "argv_args": ["{in.a}", "{in.b}", "{in.c}", "{out.dir}"],
                    "input_slots": {"b": {"default_from": "a"}},
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "a, b, c, out = sys.argv[1:5]\n"
                        "res = {'a': json.loads(Path(a).read_text())['value'], "
                        "'b': json.loads(Path(b).read_text())['value'], "
                        "'c': json.loads(Path(c).read_text())['value']}\n"
                        "(Path(out) / 'result.json').write_text(json.dumps(res))\n"
                    ),
                    "outputs": [
                        {
                            "name": "result.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["a", "b", "c"],
                            "media_type": "application/json",
                        }
                    ],
                }
            ],
            extra_files={"shared": {"value": 42}},
        )
        x_ref = refs["shared"]
        call = bind_native_fixture(db, rid, tmp)
        # Supply a=X and c=X explicitly while omitting b (which defaults from a)
        adopted = v6_decisions.adopt(
            db,
            **call,
            decision=draft(
                {**branch(), "budget_limits": {"cpu_seconds": 120, "job_submissions": 4}},
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:overlap",
                    "capability": "demo-overlap@1",
                    "inputs": {"a": x_ref, "c": x_ref},
                    "parameters": {},
                    "depends_on": [],
                    "question": "Verify G-218 explicit duplicate ref preservation.",
                },
            ),
        )
        nid = adopted["aliases"]["local:overlap"]
        spec = json.loads(db.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()[0])
        self.assertEqual(spec["input_role_order"], ["a", "b", "c"])
        self.assertEqual(
            [(e["role"], e["ref"], e.get("origin", "explicit")) for e in spec["input_edges"]],
            [("a", x_ref, "explicit"), ("b", x_ref, "default_from:a"), ("c", x_ref, "explicit")],
        )
        self.assertEqual(fault_triage.requested_slots_for_node(db, nid), {"a": x_ref, "c": x_ref})

        settled = graph_helper.NamedOutputs.settle(self, [nid], db)[nid]
        self.assertEqual(settled["status"], "SUCCEEDED")
        self.assertEqual(ArtifactService(db).read_json(settled["result_ref"]), {"a": 42, "b": 42, "c": 42})

        req = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])
        edges = req["binding"]["input_edges"]
        self.assertEqual([e["role"] for e in edges], ["a", "b", "c"])
        self.assertIsNone(edges[0].get("origin"))
        self.assertEqual(edges[1].get("origin"), "default_from:a")
        self.assertIsNone(edges[2].get("origin"))
        # Also verify G-218 recipe save -> instantiate -> native canonical_json(sort_keys=True) ->
        # adopt -> settle -> re-save keeps requested_slots strictly explicit ({a, c}, never b) and REUSES job!
        card_g218 = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "overlap-default-from",
                "version": "1",
                "title": "Overlap duplicate ref with default_from",
                "units": "counts",
                "missing_values": "Fail",
                "id_alignment": "Explicit named roles",
                "nodes": [{"slot": "overlap", "node_id": nid}],
                "inputs": [{"name": "shared", "artifact_ref": x_ref}],
            },
        )
        br_id = adopted["aliases"]["local:sample"]
        inst_raw = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card_g218["reference"],
                "digest": card_g218["digest"],
                "prefix": "re218",
                "branch": br_id,
                "inputs": {"shared": x_ref},
            },
        )
        # Round-trip through native wire encoding (ids.canonical_json sets sort_keys=True!)
        inst_wire = json.loads(ids.canonical_json(inst_raw))
        self.assertEqual(
            inst_wire["ops"][0]["inputs"],
            [{"role": "a", "ref": x_ref}, {"role": "c", "ref": x_ref}],
        )
        v6_goal.ensure_task(db, rid)
        call2 = bind_native_fixture(db, rid, tmp)
        re_ad = v6_decisions.adopt(db, **call2, decision=draft(*inst_wire["ops"]))
        re_nid = re_ad["aliases"]["local:re218-overlap"]
        self.assertEqual(fault_triage.requested_slots_for_node(db, re_nid), {"a": x_ref, "c": x_ref})
        re_set = graph_helper.NamedOutputs.settle(self, [re_nid], db)[re_nid]
        self.assertEqual(re_set["status"], "REUSED")
        self.assertEqual(re_set["job_id"], settled["job_id"])

    def test_g226_named_inputs_with_numeric_input_ports_survive_recipe_wire_roundtrip_and_resave(self):
        """Codex G-226 #1: named shorthand + numeric input_ports preserves distinct named outputs across save->instantiate->canonical_json->adopt->settle->resave."""
        db, rid, tmp, refs = _start_custom_plugin_goal(
            self,
            methods=[
                {
                    "cap_id": "split-bounds",
                    "argv_args": ["{in.readings}", "{out.dir}"],
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "values = json.loads(Path(sys.argv[1]).read_bytes())['readings']\n"
                        "for name, value in zip(('mean', 'next', 'optional'), (sum(values), min(values), max(values))):\n"
                        "    (Path(sys.argv[2]) / (name + '.json')).write_text(json.dumps({'readings': [value]}))\n"
                    ),
                    "outputs": [
                        {"name": "mean.json", "kind": "file:series_statistic", "required": True, "nature": "analysis", "source_roles": ["readings"], "media_type": "application/json"},
                        {"name": "next.json", "kind": "file:series_statistic", "required": True, "nature": "analysis", "source_roles": ["readings"], "media_type": "application/json"},
                        {"name": "optional.json", "kind": "file:series_statistic", "required": True, "nature": "analysis", "source_roles": ["readings"], "media_type": "application/json"},
                    ],
                }
            ],
            extra_files={"series_in": {"readings": [1, 3, 5]}},
        )
        call = bind_native_fixture(db, rid, tmp)
        adopted = v6_decisions.adopt(
            db,
            **call,
            decision=draft(
                {**branch(), "budget_limits": {"cpu_seconds": 240, "job_submissions": 10}},
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:split",
                    "capability": "split-bounds@1",
                    "inputs": {"readings": refs["series_in"]},
                    "parameters": {},
                    "depends_on": [],
                    "question": "Produce mean/next/optional outputs.",
                },
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:second",
                    "capability": "split-bounds@1",
                    "inputs": {"readings": "local:split"},
                    "input_ports": [{"index": 0, "output": "next.json"}],
                    "parameters": {},
                    "depends_on": ["local:split"],
                    "question": "Consume next.json via named shorthand + numeric input_ports.",
                },
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:third",
                    "capability": "split-bounds@1",
                    "inputs": {"readings": "local:split"},
                    "input_ports": [{"index": 0, "output": "optional.json"}],
                    "parameters": {},
                    "depends_on": ["local:split"],
                    "question": "Consume optional.json via named shorthand + numeric input_ports.",
                },
            ),
        )
        split_id = adopted["aliases"]["local:split"]
        second_id = adopted["aliases"]["local:second"]
        third_id = adopted["aliases"]["local:third"]
        br_id = adopted["aliases"]["local:sample"]

        # Spec input_edges MUST already carry the merged output selector before settlement or save!
        for nid, expected_out in ((second_id, "next.json"), (third_id, "optional.json")):
            spec = json.loads(db.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()[0])
            self.assertEqual(spec["input_edges"][0].get("output"), expected_out)

        settled = graph_helper.NamedOutputs.settle(self, [split_id, second_id, third_id], db)
        assets = ArtifactService(db)
        second_val = assets.read_json(settled[second_id]["result_ref"])
        third_val = assets.read_json(settled[third_id]["result_ref"])
        self.assertEqual(second_val, {"readings": [1]})
        self.assertEqual(third_val, {"readings": [5]})

        # Save recipe -> instantiate -> encode/decode via ids.canonical_json (sort_keys=True) -> adopt -> settle -> re-save
        card1 = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "named-ports-roundtrip",
                "version": "1",
                "title": "Distinct named outputs via named shorthand",
                "units": "counts",
                "missing_values": "Fail",
                "id_alignment": "By role and named output",
                "nodes": [
                    {"slot": "split", "node_id": split_id},
                    {"slot": "second", "node_id": second_id},
                    {"slot": "third", "node_id": third_id},
                ],
                "inputs": [{"name": "series", "artifact_ref": refs["series_in"]}],
            },
        )
        inst = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card1["reference"],
                "digest": card1["digest"],
                "prefix": "rt",
                "branch": br_id,
                "inputs": {"series": refs["series_in"]},
            },
        )
        inst_wire = json.loads(ids.canonical_json(inst))
        by_node = {op["node"]: op for op in inst_wire["ops"]}
        self.assertEqual(by_node["local:rt-second"]["inputs"], [{"role": "readings", "ref": "local:rt-split", "output": "next.json"}])
        self.assertEqual(by_node["local:rt-third"]["inputs"], [{"role": "readings", "ref": "local:rt-split", "output": "optional.json"}])
        self.assertNotIn("input_ports", by_node["local:rt-second"])
        self.assertNotIn("input_ports", by_node["local:rt-third"])

        v6_goal.ensure_task(db, rid)
        call2 = bind_native_fixture(db, rid, tmp)
        re_ad = v6_decisions.adopt(db, **call2, decision=draft(*inst_wire["ops"]))
        re_split = re_ad["aliases"]["local:rt-split"]
        re_second = re_ad["aliases"]["local:rt-second"]
        re_third = re_ad["aliases"]["local:rt-third"]
        re_set = graph_helper.NamedOutputs.settle(self, [re_split, re_second, re_third], db)
        for orig_id, new_id in ((split_id, re_split), (second_id, re_second), (third_id, re_third)):
            self.assertEqual(re_set[new_id]["status"], "REUSED")
            self.assertEqual(re_set[new_id]["job_id"], settled[orig_id]["job_id"])
        self.assertEqual(assets.read_json(re_set[re_second]["result_ref"]), second_val)
        self.assertEqual(assets.read_json(re_set[re_third]["result_ref"]), third_val)
        self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 3)

        # Re-saving the replayed subgraph produces the exact same digest!
        card2 = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "named-ports-roundtrip",
                "version": "1",
                "title": "Distinct named outputs via named shorthand",
                "units": "counts",
                "missing_values": "Fail",
                "id_alignment": "By role and named output",
                "nodes": [
                    {"slot": "split", "node_id": re_split},
                    {"slot": "second", "node_id": re_second},
                    {"slot": "third", "node_id": re_third},
                ],
                "inputs": [{"name": "series", "artifact_ref": refs["series_in"]}],
            },
        )
        self.assertEqual(card2["digest"], card1["digest"])

    def test_custom_bind_reversed_grouped_dict_still_preserves_caller_order(self):
        """Codex G-226 polish: custom bind() building reversed dict still keeps caller grouped order."""
        from gx_core.capabilities import contract as contract_mod

        mdoc = {
            "capability_id": "grouped-custom-bind",
            "version": "1",
            "entry": {"argv_template": ["run", "{in.spec}", "{inputs.json}", "{out.dir}"]},
            "applicable_domain": {"gx.method_contract/1": {"inputs_json_format": "ordered_array"}},
            "outputs": [{"name": "out.json", "kind": "analysis", "required": True}],
        }
        mc = contract_mod.compile_contract(mdoc, has_custom_bind=True)
        edges = contract_mod.resolve_named_inputs(
            mc,
            [
                {"role": "spec", "ref": "gxa_spec"},
                {"role": "input_west", "ref": "gxa_w"},
                {"role": "input_east", "ref": "gxa_e"},
            ],
        )

        def _reversed_bind(ctx, cap, refs, params):
            # Intentionally return keys in reverse order: input_east, input_west, spec
            return {"input_east": refs[2], "input_west": refs[1], "spec": refs[0]}, params

        wrapped = contract_mod.wrap_legacy_hooks(mc, SimpleNamespace(validate=None, bind=_reversed_bind))
        bound_named, _ = wrapped(SimpleNamespace(inputs=[e.ref for e in edges]), edges, {}, run_validate=False)
        self.assertEqual(list(bound_named.keys()), ["spec", "input_west", "input_east"])

    def test_g227_staged_recipe_v4_enforces_named_roles_and_allows_legal_rebind(self):
        """Codex G-227: /4 staged recipe verifies roles on adopt, resume (_bound_nodes), and nested composition, while allowing legal material rebinding."""
        worker_src = (
            "import json, sys\nfrom pathlib import Path\n"
            "spec_p, inputs_arg, out = sys.argv[1:4]\n"
            "raw = json.loads(inputs_arg)\n"
            "grouped = [item for item in raw if item['role'] != 'spec']\n"
            "order = [item['role'] for item in grouped]\n"
            "vals = [json.loads(Path(item['path']).read_text())['reading'] for item in grouped]\n"
            "(Path(out) / 'summary.json').write_text(json.dumps({'fmt': 'ordered_array', 'order': order, 'vals': vals}))\n"
        )
        db, rid, tmp, refs = _start_custom_plugin_goal(
            self,
            methods=[
                {
                    "cap_id": "grouped-staged-sensor",
                    "argv_args": ["{in.spec}", "{inputs.json}", "{out.dir}"],
                    "entry_extra": {"inputs_json_format": "ordered_array"},
                    "script_src": worker_src,
                    "outputs": [
                        {
                            "name": "summary.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["spec"],
                            "media_type": "application/json",
                        }
                    ],
                }
            ],
            extra_files={
                "spec": {"mode": "ordered"},
                "west": {"station": "west", "reading": 10.5},
                "west_alt": {"station": "west_alt", "reading": 99.0},
                "east": {"station": "east", "reading": 20.5},
            },
        )
        call = bind_native_fixture(db, rid, tmp)
        adopted = v6_decisions.adopt(
            db,
            **call,
            decision=draft(
                {**branch(), "budget_limits": {"cpu_seconds": 360, "job_submissions": 12}},
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:ord",
                    "capability": "grouped-staged-sensor@1",
                    "inputs": [
                        {"role": "spec", "ref": refs["spec"]},
                        {"role": "input_west", "ref": refs["west"]},
                        {"role": "input_east", "ref": refs["east"]},
                    ],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Ordered station comparison.",
                },
            ),
        )
        ord_id = adopted["aliases"]["local:ord"]
        br_id = adopted["aliases"]["local:sample"]
        settled = graph_helper.NamedOutputs.settle(self, [ord_id], db)[ord_id]
        self.assertEqual(settled["status"], "SUCCEEDED")

        # Save as gx.research-recipe/4 (staged recipe with decision_points)
        card = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "staged-ordered-stations",
                "version": "1",
                "title": "Staged ordered station comparison",
                "units": "celsius",
                "missing_values": "Fail on missing",
                "id_alignment": "Explicit named station roles",
                "nodes": [{"slot": "compare", "node_id": ord_id}],
                "inputs": [
                    {"name": "spec", "artifact_ref": refs["spec"]},
                    {"name": "west", "artifact_ref": refs["west"]},
                    {"name": "east", "artifact_ref": refs["east"]},
                ],
                "decision_points": [
                    {"step": "compare", "output": "summary.json", "question": "Which station has a larger measured change?"}
                ],
            },
        )
        inst = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card["reference"],
                "digest": card["digest"],
                "prefix": "st",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        inst_wire = json.loads(ids.canonical_json(inst))

        # 1) Negative adoption: swapping input_west <-> input_east while claiming original recipe_decision MUST fail!
        swapped_op = deepcopy(inst_wire["ops"][0])
        swapped_op["inputs"][1]["role"], swapped_op["inputs"][2]["role"] = (
            swapped_op["inputs"][2]["role"],
            swapped_op["inputs"][1]["role"],
        )
        v6_goal.ensure_task(db, rid)
        call_bad = bind_native_fixture(db, rid, tmp)
        with self.assertRaises(SchemaInvalid) as role_err:
            v6_decisions.adopt(db, **call_bad, decision=draft(swapped_op))
        self.assertEqual(role_err.exception.details.get("reason"), "recipe_step_role_mismatch")
        self.assertEqual(role_err.exception.details.get("expected_roles"), ["spec", "input_west", "input_east"])
        self.assertEqual(role_err.exception.details.get("actual_roles"), ["spec", "input_east", "input_west"])

        # 2) Positive adoption + same-prefix resume hits bound_steps["compare"] with ops=[]
        re_ad = v6_decisions.adopt(db, **call_bad, decision=draft(*inst_wire["ops"]))
        re_id = re_ad["aliases"]["local:st-compare"]
        re_set = graph_helper.NamedOutputs.settle(self, [re_id], db)[re_id]
        self.assertEqual(re_set["status"], "REUSED")
        resumed = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card["reference"],
                "digest": card["digest"],
                "prefix": "st",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        self.assertEqual(resumed.get("bound_steps"), {"compare": re_id})
        self.assertEqual(resumed["ops"], [])

        # 3) Negative _bound_nodes check: if an existing DB node has swapped roles under the same alias/digest,
        #    re-instantiating MUST NOT report it in bound_steps!
        orig_spec_json = db.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (re_id,)).fetchone()[0]
        corrupted_spec = json.loads(orig_spec_json)
        corrupted_spec["input_role_order"] = ["spec", "input_east", "input_west"]
        corrupted_spec["input_edges"][1]["role"], corrupted_spec["input_edges"][2]["role"] = "input_east", "input_west"
        with store.transaction(db, transaction_owner="Test", operation="simulate_swapped_row", run_id=rid) as tx:
            tx.execute("UPDATE v6_nodes SET spec_json=? WHERE node_id=?", (ids.canonical_json(corrupted_spec), re_id))
        resumed_bad = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card["reference"],
                "digest": card["digest"],
                "prefix": "st",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        self.assertNotIn("compare", resumed_bad.get("bound_steps") or {})
        self.assertEqual(len(resumed_bad["ops"]), 1)
        # Restore clean node row
        with store.transaction(db, transaction_owner="Test", operation="restore_row", run_id=rid) as tx:
            tx.execute("UPDATE v6_nodes SET spec_json=? WHERE node_id=?", (orig_spec_json, re_id))

        # 4) Legal material rebinding: swapping west -> west_alt with exact saved roles is ACCEPTED & runs!
        inst_alt = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card["reference"],
                "digest": card["digest"],
                "prefix": "alt",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west_alt"], "east": refs["east"]},
            },
        )
        inst_alt_wire = json.loads(ids.canonical_json(inst_alt))
        self.assertEqual(len(inst_alt_wire["ops"]), 1)
        v6_goal.ensure_task(db, rid)
        call_alt = bind_native_fixture(db, rid, tmp)
        alt_ad = v6_decisions.adopt(db, **call_alt, decision=draft(*inst_alt_wire["ops"]))
        alt_id = alt_ad["aliases"]["local:alt-compare"]
        alt_set = graph_helper.NamedOutputs.settle(self, [alt_id], db)[alt_id]
        self.assertEqual(alt_set["status"], "SUCCEEDED")
        self.assertEqual(
            ArtifactService(db).read_json(alt_set["result_ref"]),
            {"fmt": "ordered_array", "order": ["input_west", "input_east"], "vals": [99.0, 20.5]},
        )

        # 5) Nested composition (_linked) rejects a parent step whose roles are swapped relative to child /4 recipe
        from gx_core.p0 import recipe_stages

        saved_def = json.loads(
            db.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference=?", (card["reference"],)).fetchone()[0]
        )
        swapped_parent = deepcopy(saved_def)
        swapped_parent["reference"] = "parent-swapped@1"
        swapped_parent["steps"][0]["input_role_order"] = ["spec", "input_east", "input_west"]
        with self.assertRaises(SchemaInvalid):
            recipe_stages._linked(
                db,
                swapped_parent,
                {
                    "recipe": card["reference"],
                    "digest": card["digest"],
                    "steps": {"compare": "compare"},
                    "inputs": {"spec": "spec", "west": "west", "east": "east"},
                },
                [],
                [],
            )

        # 6) Codex G-228: positional /4 staged recipe vs cross-syntax named candidate
        #    - positional replay passes & binds;
        #    - named candidate with swapped/changed roles (spec, input_east, input_west) is REJECTED on adopt & not bound;
        #    - named candidate with contract-proven positional roles (spec, input_A, input_B) PASSES & REUSES!
        v6_goal.ensure_task(db, rid)
        call_pos = bind_native_fixture(db, rid, tmp)
        pos_ad = v6_decisions.adopt(
            db,
            **call_pos,
            decision=draft(
                {
                    "op": "add_node",
                    "branch": br_id,
                    "node": "local:pos_ord",
                    "capability": "grouped-staged-sensor@1",
                    "inputs": [refs["spec"], refs["west"], refs["east"]],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Positional grouped baseline.",
                }
            ),
        )
        pos_id = pos_ad["aliases"]["local:pos_ord"]
        pos_set = graph_helper.NamedOutputs.settle(self, [pos_id], db)[pos_id]
        self.assertEqual(
            ArtifactService(db).read_json(pos_set["result_ref"]),
            {"fmt": "ordered_array", "order": ["input_A", "input_B"], "vals": [10.5, 20.5]},
        )
        pos_card = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "staged-positional-stations",
                "version": "1",
                "title": "Positional staged station comparison",
                "units": "celsius",
                "missing_values": "Fail on missing",
                "id_alignment": "Positional contract order",
                "nodes": [{"slot": "compare", "node_id": pos_id}],
                "inputs": [
                    {"name": "spec", "artifact_ref": refs["spec"]},
                    {"name": "west", "artifact_ref": refs["west"]},
                    {"name": "east", "artifact_ref": refs["east"]},
                ],
                "decision_points": [
                    {"step": "compare", "output": "summary.json", "question": "Which station changed more?"}
                ],
            },
        )
        pos_inst = json.loads(
            ids.canonical_json(
                v6_recipes.instantiate(
                    db,
                    rid,
                    {
                        "recipe": pos_card["reference"],
                        "digest": pos_card["digest"],
                        "prefix": "pos",
                        "branch": br_id,
                        "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
                    },
                )
            )
        )
        # 6a) Swapped/renamed cross-syntax submission MUST be rejected before adoption
        bad_named_op = deepcopy(pos_inst["ops"][0])
        bad_named_op["inputs"] = [
            {"role": r, "ref": x} for r, x in zip(("spec", "input_east", "input_west"), bad_named_op["inputs"], strict=True)
        ]
        v6_goal.ensure_task(db, rid)
        call_p2 = bind_native_fixture(db, rid, tmp)
        with self.assertRaises(SchemaInvalid) as pos_err:
            v6_decisions.adopt(db, **call_p2, decision=draft(bad_named_op))
        self.assertEqual(pos_err.exception.details.get("reason"), "recipe_step_role_mismatch")
        self.assertEqual(pos_err.exception.details.get("expected_roles"), ["spec", "input_A", "input_B"])
        self.assertEqual(pos_err.exception.details.get("actual_roles"), ["spec", "input_east", "input_west"])

        # 6b) Contract-proven equivalent cross-syntax named submission (spec, input_A, input_B) PASSES & REUSES!
        equiv_named_op = deepcopy(pos_inst["ops"][0])
        equiv_named_op["inputs"] = [
            {"role": r, "ref": x} for r, x in zip(("spec", "input_A", "input_B"), equiv_named_op["inputs"], strict=True)
        ]
        eq_ad = v6_decisions.adopt(db, **call_p2, decision=draft(equiv_named_op))
        eq_id = eq_ad["aliases"]["local:pos-compare"]
        eq_set = graph_helper.NamedOutputs.settle(self, [eq_id], db)[eq_id]
        self.assertEqual(eq_set["status"], "REUSED")
        self.assertEqual(eq_set["job_id"], pos_set["job_id"])

        # Resume hits bound_steps for equivalent node
        resumed_eq = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": pos_card["reference"],
                "digest": pos_card["digest"],
                "prefix": "pos",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        self.assertEqual(resumed_eq.get("bound_steps"), {"compare": eq_id})
        self.assertEqual(resumed_eq["ops"], [])

        # 6c) Corrupted DB row with changed named roles under same alias MUST NOT match _bound_nodes
        eq_spec_json = db.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (eq_id,)).fetchone()[0]
        bad_eq_spec = json.loads(eq_spec_json)
        bad_eq_spec["input_role_order"] = ["spec", "input_east", "input_west"]
        bad_eq_spec["input_edges"][1]["role"], bad_eq_spec["input_edges"][2]["role"] = "input_east", "input_west"
        with store.transaction(db, transaction_owner="Test", operation="sim_pos_mismatch", run_id=rid) as tx:
            tx.execute("UPDATE v6_nodes SET spec_json=? WHERE node_id=?", (ids.canonical_json(bad_eq_spec), eq_id))
        resumed_pos_bad = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": pos_card["reference"],
                "digest": pos_card["digest"],
                "prefix": "pos",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        self.assertNotIn("compare", resumed_pos_bad.get("bound_steps") or {})
        self.assertEqual(len(resumed_pos_bad["ops"]), 1)
        with store.transaction(db, transaction_owner="Test", operation="restore_pos_row", run_id=rid) as tx:
            tx.execute("UPDATE v6_nodes SET spec_json=? WHERE node_id=?", (eq_spec_json, eq_id))

        # 6d) Pure positional replay with new prefix ALSO passes & REUSES!
        pos_inst2 = json.loads(
            ids.canonical_json(
                v6_recipes.instantiate(
                    db,
                    rid,
                    {
                        "recipe": pos_card["reference"],
                        "digest": pos_card["digest"],
                        "prefix": "pos2",
                        "branch": br_id,
                        "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
                    },
                )
            )
        )
        v6_goal.ensure_task(db, rid)
        call_p3 = bind_native_fixture(db, rid, tmp)
        p2_ad = v6_decisions.adopt(db, **call_p3, decision=draft(*pos_inst2["ops"]))
        p2_id = p2_ad["aliases"]["local:pos2-compare"]
        p2_set = graph_helper.NamedOutputs.settle(self, [p2_id], db)[p2_id]
        self.assertEqual(p2_set["status"], "REUSED")
        self.assertEqual(p2_set["job_id"], pos_set["job_id"])

    def test_g211_grouped_inputs_order_launch_plan_and_recipe_roundtrip(self):
        worker_src = (
            "import json, sys\nfrom pathlib import Path\n"
            "spec_p, inputs_arg, out = sys.argv[1:4]\n"
            "raw = json.loads(inputs_arg)\n"
            "if isinstance(raw, list):\n"
            "    grouped = [item for item in raw if item['role'] != 'spec']\n"
            "    order = [item['role'] for item in grouped]\n"
            "    vals = [json.loads(Path(item['path']).read_text())['reading'] for item in grouped]\n"
            "    fmt = 'ordered_array'\n"
            "else:\n"
            "    order = [k for k in raw.keys() if k != 'spec']\n"
            "    vals = [json.loads(Path(raw[k]).read_text())['reading'] for k in order]\n"
            "    fmt = 'legacy_object'\n"
            "(Path(out) / 'summary.json').write_text(json.dumps({'fmt': fmt, 'order': order, 'vals': vals}))\n"
        )
        out_decl = [
            {
                "name": "summary.json",
                "kind": "file:series_statistic",
                "required": True,
                "nature": "analysis",
                "source_roles": ["spec"],
                "media_type": "application/json",
            }
        ]
        db, rid, tmp, refs = _start_custom_plugin_goal(
            self,
            methods=[
                {
                    "cap_id": "grouped-ordered-sensor",
                    "argv_args": ["{in.spec}", "{inputs.json}", "{out.dir}"],
                    "entry_extra": {"inputs_json_format": "ordered_array"},
                    "script_src": worker_src,
                    "outputs": out_decl,
                },
                {
                    "cap_id": "grouped-legacy-sensor",
                    "argv_args": ["{in.spec}", "{inputs.json}", "{out.dir}"],
                    "script_src": worker_src,
                    "outputs": out_decl,
                },
            ],
            extra_files={
                "spec": {"mode": "ordered"},
                "west": {"station": "west", "reading": 10.5},
                "east": {"station": "east", "reading": 20.5},
            },
        )
        call = bind_native_fixture(db, rid, tmp)
        # Note: input_west intentionally precedes input_east (reverse of alphabetical!)
        named_grouped = [
            {"role": "spec", "ref": refs["spec"]},
            {"role": "input_west", "ref": refs["west"]},
            {"role": "input_east", "ref": refs["east"]},
        ]
        adopted = v6_decisions.adopt(
            db,
            **call,
            decision=draft(
                {**branch(), "budget_limits": {"cpu_seconds": 240, "job_submissions": 8}},
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:ord",
                    "capability": "grouped-ordered-sensor@1",
                    "inputs": named_grouped,
                    "parameters": {},
                    "depends_on": [],
                    "question": "Ordered grouped inputs test.",
                },
                {
                    "op": "add_node",
                    "branch": "local:sample",
                    "node": "local:leg",
                    "capability": "grouped-legacy-sensor@1",
                    "inputs": named_grouped,
                    "parameters": {},
                    "depends_on": [],
                    "question": "Legacy grouped inputs format parity test.",
                },
            ),
        )
        ord_id = adopted["aliases"]["local:ord"]
        leg_id = adopted["aliases"]["local:leg"]
        settled = graph_helper.NamedOutputs.settle(self, [ord_id, leg_id], db)
        self.assertEqual(settled[ord_id]["status"], "SUCCEEDED")
        self.assertEqual(settled[leg_id]["status"], "SUCCEEDED")

        assets = ArtifactService(db)
        ord_doc = assets.read_json(settled[ord_id]["result_ref"])
        leg_doc = assets.read_json(settled[leg_id]["result_ref"])
        # Ordered array preserves exact call order: input_west BEFORE input_east!
        self.assertEqual(ord_doc, {"fmt": "ordered_array", "order": ["input_west", "input_east"], "vals": [10.5, 20.5]})
        # Legacy default keeps exact canonical JSON object bytes (keys sorted alphabetically per ids.canonical_json)
        self.assertEqual(leg_doc["fmt"], "legacy_object")
        self.assertEqual(leg_doc["order"], ["input_east", "input_west"])

        # Recipe save + instantiate -> native canonical_json(sort_keys=True) wire round-trip
        # MUST keep input_west before input_east and REUSE the exact settled Job!
        card = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "ordered-stations",
                "version": "1",
                "title": "Ordered station comparison",
                "units": "celsius",
                "missing_values": "Fail on missing",
                "id_alignment": "Explicit named station roles",
                "nodes": [{"slot": "compare", "node_id": ord_id}],
                "inputs": [
                    {"name": "spec", "artifact_ref": refs["spec"]},
                    {"name": "west", "artifact_ref": refs["west"]},
                    {"name": "east", "artifact_ref": refs["east"]},
                ],
            },
        )
        br_id = adopted["aliases"]["local:sample"]
        inst = v6_recipes.instantiate(
            db,
            rid,
            {
                "recipe": card["reference"],
                "digest": card["digest"],
                "prefix": "recheck",
                "branch": br_id,
                "inputs": {"spec": refs["spec"], "west": refs["west"], "east": refs["east"]},
            },
        )
        # Round-trip through exact native wire encoding (sort_keys=True)!
        inst_wire = json.loads(ids.canonical_json(inst))
        self.assertEqual(
            [item["role"] for item in inst_wire["ops"][0]["inputs"]],
            ["spec", "input_west", "input_east"],
        )

        v6_goal.ensure_task(db, rid)
        call2 = bind_native_fixture(db, rid, tmp)
        re_adopted = v6_decisions.adopt(db, **call2, decision=draft(*inst_wire["ops"]))
        re_id = re_adopted["aliases"]["local:recheck-compare"]
        re_settled = graph_helper.NamedOutputs.settle(self, [re_id], db)[re_id]
        self.assertEqual(re_settled["status"], "REUSED")
        self.assertEqual(re_settled["job_id"], settled[ord_id]["job_id"])
        self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 2)

        # Re-saving the replayed node preserves exact digest & role order
        card_resave = v6_recipes.save(
            db,
            rid,
            {
                "recipe_id": "ordered-stations",
                "version": "1",
                "title": "Ordered station comparison",
                "units": "celsius",
                "missing_values": "Fail on missing",
                "id_alignment": "Explicit named station roles",
                "nodes": [{"slot": "compare", "node_id": re_id}],
                "inputs": [
                    {"name": "spec", "artifact_ref": refs["spec"]},
                    {"name": "west", "artifact_ref": refs["west"]},
                    {"name": "east", "artifact_ref": refs["east"]},
                ],
            },
        )
        self.assertEqual(card_resave["digest"], card["digest"])

    def test_swap_method_b_to_c_keep_a_reject_d_and_swap_readings_changes_delegation(self):
        db, rid, tmp, refs = _start_custom_plugin_goal(
            self,
            methods=[
                {
                    "cap_id": "station-qc",
                    "argv_args": ["{in.west}", "{in.east}", "{out.dir}"],
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "w = json.loads(Path(sys.argv[1]).read_text())\n"
                        "e = json.loads(Path(sys.argv[2]).read_text())\n"
                        "mode = 'shared_clock' if (abs(w['delta'] - e['delta']) < 0.2 and w['delta'] > 1.0) "
                        "else ('single_west' if w['delta'] > 1.0 else 'nominal')\n"
                        "(Path(sys.argv[3]) / 'qc.json').write_text(json.dumps({'mode': mode, 'w': w['delta'], 'e': e['delta']}))\n"
                    ),
                    "outputs": [
                        {
                            "name": "qc.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["west", "east"],
                            "media_type": "application/json",
                        }
                    ],
                },
                {
                    "cap_id": "recalibrate-linear",
                    "argv_args": ["{in.qc}", "{out.dir}"],
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "q = json.loads(Path(sys.argv[1]).read_text())\n"
                        "(Path(sys.argv[2]) / 'fit.json').write_text(json.dumps({'method': 'B', 'correction': -q['w']}))\n"
                    ),
                    "outputs": [
                        {
                            "name": "fit.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["qc"],
                            "media_type": "application/json",
                        }
                    ],
                },
                {
                    "cap_id": "recalibrate-robust",
                    "argv_args": ["{in.qc}", "{out.dir}"],
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "q = json.loads(Path(sys.argv[1]).read_text())\n"
                        "(Path(sys.argv[2]) / 'fit.json').write_text(json.dumps({'method': 'C', 'correction': -0.5 * q['w']}))\n"
                    ),
                    "outputs": [
                        {
                            "name": "fit.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["qc"],
                            "media_type": "application/json",
                        }
                    ],
                },
                {
                    "cap_id": "needs-clock-ref",
                    "argv_args": ["{in.qc}", "{in.clock_ref}", "{out.dir}"],
                    "script_src": (
                        "import json, sys\nfrom pathlib import Path\n"
                        "(Path(sys.argv[3]) / 'fit.json').write_text(json.dumps({'method': 'D'}))\n"
                    ),
                    "outputs": [
                        {
                            "name": "fit.json",
                            "kind": "file:series_statistic",
                            "required": True,
                            "nature": "analysis",
                            "source_roles": ["qc", "clock_ref"],
                            "media_type": "application/json",
                        }
                    ],
                },
            ],
            extra_files={
                "west_drift": {"station": "west", "delta": 4.2, "clock_shift": False},
                "east_flat": {"station": "east", "delta": 0.1, "clock_shift": False},
                "west_sync": {"station": "west", "delta": 3.0, "clock_shift": True},
                "east_sync": {"station": "east", "delta": 3.0, "clock_shift": True},
            },
        )

        # 1) Run A + B on single-station drift readings
        call1 = bind_native_fixture(db, rid, tmp)
        r1 = v6_decisions.adopt(
            db,
            **call1,
            decision=draft(
                {**branch(), "branch": "local:west_br", "budget_limits": {"cpu_seconds": 360, "job_submissions": 10}},
                {**branch(), "branch": "local:east_br", "budget_limits": {"cpu_seconds": 120, "job_submissions": 4}},
                {
                    "op": "add_node",
                    "branch": "local:west_br",
                    "node": "local:step_a",
                    "capability": "station-qc@1",
                    "inputs": {"west": refs["west_drift"], "east": refs["east_flat"]},
                    "parameters": {},
                    "depends_on": [],
                    "question": "Classify station drift.",
                },
                {
                    "op": "add_node",
                    "branch": "local:west_br",
                    "node": "local:step_b",
                    "capability": "recalibrate-linear@1",
                    "inputs": [{"role": "qc", "ref": "local:step_a", "output": "qc.json"}],
                    "parameters": {},
                    "depends_on": ["local:step_a"],
                    "question": "Linear recalibration on drifting station.",
                },
            ),
        )
        a_id = r1["aliases"]["local:step_a"]
        b_id = r1["aliases"]["local:step_b"]
        west_br = r1["aliases"]["local:west_br"]
        east_br = r1["aliases"]["local:east_br"]
        s1 = graph_helper.NamedOutputs.settle(self, [a_id, b_id], db)
        self.assertEqual(ArtifactService(db).read_json(s1[a_id]["result_ref"])["mode"], "single_west")
        self.assertEqual(ArtifactService(db).read_json(s1[b_id]["result_ref"])["method"], "B")
        # Untouched east branch ran 0 jobs
        self.assertEqual(
            db.execute("SELECT count(*) FROM v6_nodes WHERE run_id=? AND branch_id=?", (rid, east_br)).fetchone()[0],
            0,
        )

        # 2) Swap B -> C keeping A (0 re-run of A!) and reject D missing clock_ref
        v6_goal.ensure_task(db, rid)
        call2 = bind_native_fixture(db, rid, tmp)
        with self.assertRaises(SchemaInvalid) as rej_d:
            v6_decisions.adopt(
                db,
                **call2,
                decision=draft(
                    {
                        "op": "add_node",
                        "branch": west_br,
                        "node": "local:step_d",
                        "capability": "needs-clock-ref@1",
                        "inputs": [{"role": "qc", "ref": a_id, "output": "qc.json"}],
                        "parameters": {},
                        "depends_on": [a_id],
                        "question": "Incompatible D missing clock_ref.",
                    }
                ),
            )
        self.assertIn(rej_d.exception.details.get("reason"), ("missing_input_role", "prerequisite_missing"))
        self.assertIn("clock_ref", str(rej_d.exception))

        r2 = v6_decisions.adopt(
            db,
            **call2,
            decision=draft(
                {
                    "op": "add_node",
                    "branch": west_br,
                    "node": "local:step_c",
                    "capability": "recalibrate-robust@1",
                    "inputs": [{"role": "qc", "ref": a_id, "output": "qc.json"}],
                    "parameters": {},
                    "depends_on": [a_id],
                    "question": "Swap B -> C reusing settled A.",
                }
            ),
        )
        c_id = r2["aliases"]["local:step_c"]
        s2 = graph_helper.NamedOutputs.settle(self, [c_id], db)
        self.assertEqual(ArtifactService(db).read_json(s2[c_id]["result_ref"])["method"], "C")
        # A was NOT re-run (only 3 physical jobs total: A, B, C)
        self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 3)

        # 3) Swap readings to synchronized shift -> produces shared_clock instead of single_west;
        #    an evidence_gate requiring mode=='single_west' parks downstream consumer cleanly!
        v6_goal.ensure_task(db, rid)
        call3 = bind_native_fixture(db, rid, tmp)
        r3 = v6_decisions.adopt(
            db,
            **call3,
            decision=draft(
                {**branch(), "branch": "local:clock_br", "budget_limits": {"cpu_seconds": 240, "job_submissions": 6}},
                {
                    "op": "add_node",
                    "branch": "local:clock_br",
                    "node": "local:sync_qc",
                    "capability": "station-qc@1",
                    "inputs": {"west": refs["west_sync"], "east": refs["east_sync"]},
                    "parameters": {},
                    "depends_on": [],
                    "question": "Check synchronized shift readings.",
                },
                {
                    "op": "add_node",
                    "branch": "local:clock_br",
                    "node": "local:gated_single",
                    "capability": "recalibrate-linear@1",
                    "inputs": [{"role": "qc", "ref": "local:sync_qc", "output": "qc.json"}],
                    "parameters": {},
                    "depends_on": ["local:sync_qc"],
                    "evidence_gate": {
                        "producer_node": "local:sync_qc",
                        "producer_version": 1,
                        "output_name": "qc.json",
                        "source_role": "west",
                        "source_ref": refs["west_sync"],
                        "pointer": "/mode",
                        "equals": "single_west",
                        "require_lead_review": False,
                    },
                    "question": "Only run single-station recalibration if mode == single_west.",
                },
            ),
        )
        sync_id = r3["aliases"]["local:sync_qc"]
        gated_id = r3["aliases"]["local:gated_single"]
        s3 = graph_helper.NamedOutputs.settle(self, [sync_id], db)
        self.assertEqual(ArtifactService(db).read_json(s3[sync_id]["result_ref"])["mode"], "shared_clock")
        v6_jobs.advance(db, rid)
        gated_row = db.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?", (gated_id,)).fetchone()
        self.assertNotEqual(gated_row["status"], "SUCCEEDED")
        self.assertIsNone(gated_row["job_id"])


class Batch2SeatRoutingIsolationTests(unittest.TestCase):
    """Codex G-221 + Claude G-223: isolation, goal_version, cursor <= H, and zero B leak."""

    def _setup_reports(self, tmp: Path):
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        p0_schema.install(db)
        assets = ArtifactService(db)
        rid = "gxr_seat_iso_test"

        def put_json(tx, ref_id: str, kind: str, name: str, doc: dict):
            rec = assets.publish_bytes(
                namespace=f"{rid}/arts",
                rel_path=name,
                kind=kind,
                data=json.dumps(doc).encode("utf-8"),
                media_type="application/json",
                run_id=rid,
            )
            tx.execute("UPDATE artifacts SET artifact_ref=? WHERE artifact_ref=?", (ref_id, rec.artifact_ref))
            return rec.sha256

        with store.transaction(db, transaction_owner="Test", operation="seed", run_id=rid) as tx:
            tx.execute(
                "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
                "VALUES('gxb_s',NULL,?,'{}','{}','{}','2026-12-14T00:00:00Z','2026-12-14T00:00:00Z')",
                (rid,),
            )
            tx.execute(
                "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,"
                "agent_policy_json,agent_policy_sha256,created_at,updated_at) "
                "VALUES(?,'proj','Isolation study','ACTIVE','gxb_s','{\"inputs\":{},\"files\":[]}','{}','{}','0','2026-12-14T00:00:00Z','2026-12-14T00:00:00Z')",
                (rid,),
            )
            tx.execute(
                "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
                "VALUES(?,'Isolation study',1,'{}','[]','{}')",
                (rid,),
            )
            lead_tid = v6_goal.persist_brief(
                tx,
                rid,
                "run",
                {"run_id": rid, "scope": "run", "goal": "Isolation study", "goal_version": 1, "evidence_refs": []},
                None,
                1,
                "seed_lead_iso",
                1,
                "gxb_s",
            )
            lead_ctx = tx.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead_tid,)).fetchone()[0]
            put_json(tx, "gxa_A", "data", "a.json", {"station": "A", "note": "public"})
            put_json(
                tx,
                "gxa_B",
                "target_spec",
                "b-secret.json",
                {"forbidden_residues": ["B:999"], "closure_type": "secret_B_closure"},
            )

            # Report 1: cites {A, B} with ONLY a joint {A, B} finding + B-derived top-level constraint
            put_json(
                tx,
                "gxa_rep_ab_only",
                "module_report_bundle",
                "rep-ab.json",
                {
                    "schema": "gx.v62.module_report_bundle.1",
                    "status": "COMPLETE",
                    "closure_type": "secret_B_top_level",
                    "findings": [
                        {"text": "SECRET_B_DERIVED_FINDING using both A and B.", "source_refs": ["gxa_A", "gxa_B"]}
                    ],
                    "sources": [{"artifact_ref": "gxa_A"}, {"artifact_ref": "gxa_B"}],
                    "artifact_refs": ["gxa_A", "gxa_B"],
                },
            )
            # Report 2: cites {A, B} with Finding 1 citing {A, B} AND Finding 2 citing ONLY {A}
            put_json(
                tx,
                "gxa_rep_mixed",
                "module_report_bundle",
                "rep-mixed.json",
                {
                    "schema": "gx.v62.module_report_bundle.1",
                    "status": "COMPLETE",
                    "closure_type": "secret_B_should_not_scan",
                    "findings": [
                        {"text": "SECRET_B_FINDING must be skipped.", "source_refs": ["gxa_A", "gxa_B"]},
                        {"text": "SAFE_A_ONLY_FINDING backed strictly by A.", "source_refs": ["gxa_A"]},
                    ],
                    "sources": [{"artifact_ref": "gxa_A"}, {"artifact_ref": "gxa_B"}],
                    "artifact_refs": ["gxa_A"],
                },
            )
            # Report 3: authored by an ISOLATED module citing only {A}
            put_json(
                tx,
                "gxa_rep_iso",
                "module_report_bundle",
                "rep-iso.json",
                {
                    "schema": "gx.v62.module_report_bundle.1",
                    "status": "COMPLETE",
                    "findings": [{"text": "ISOLATED_MODULE_FINDING", "source_refs": ["gxa_A"]}],
                    "sources": [{"artifact_ref": "gxa_A"}],
                    "artifact_refs": ["gxa_A"],
                },
            )

            def add_mod(mid: str, gv: int, grant: dict):
                tx.execute(
                    "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                    "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                    "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                    "VALUES(?,?,?,?, 'm', '1', ?, 1, 'f', 'd', 'COMPLETE', ?, ?, ?, 'sha', '{}', ?, 'gxb_s', '{}', '{}', '[]')",
                    (mid, rid, f"module:{mid}", f"br_{mid}", gv, lead_tid, lead_ctx, f"ok_{mid}", ids.canonical_json(grant)),
                )

            add_mod("mod_ab_only", 1, {})
            add_mod("mod_mixed", 1, {})
            add_mod("mod_iso_author", 1, {"communication": "isolated"})
            add_mod("mod_reader_open", 1, {})
            add_mod("mod_reader_iso", 1, {"communication": "isolated"})
            add_mod("mod_reader_gv2", 2, {})

            def add_rep(mid: str, ref: str, srcs: list[str], ev: int):
                tx.execute(
                    "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,request_sha256,receipt_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (mid, rid, ref, f"op_{mid}", f"sha_{mid}", ids.canonical_json({"source_refs": srcs, "event_id": ev})),
                )

            add_rep("mod_ab_only", "gxa_rep_ab_only", ["gxa_A", "gxa_B"], 10)
            add_rep("mod_mixed", "gxa_rep_mixed", ["gxa_A", "gxa_B"], 12)
            add_rep("mod_iso_author", "gxa_rep_iso", ["gxa_A"], 14)

        return db, rid

    def test_subset_trimming_isolation_goal_version_and_cursor_enforcement(self):
        with tempfile.TemporaryDirectory() as td:
            db, rid = self._setup_reports(Path(td))
            brief_a_only = {"run_id": rid, "goal_version": 1, "goal": "Isolation study", "evidence_refs": ["gxa_A"]}

            # 1) Open reader at cursor=20 with only {A}:
            #    - mod_ab_only (only {A,B} finding + B constraint) -> OMITTED completely!
            #    - mod_iso_author (isolated author) -> OMITTED completely!
            #    - mod_mixed -> ONLY safe A-only finding kept; ZERO secret_B text or constraint!
            hdr = seat_routing.build_pinned_handoff_header(
                db, rid, "module:mod_reader_open", brief_a_only, through_cursor=20
            )
            mids = [h["module_instance_id"] for h in hdr["signed_module_handoffs"]]
            self.assertEqual(mids, ["mod_mixed"])
            entry = hdr["signed_module_handoffs"][0]
            self.assertEqual(entry["finding_excerpt"], "SAFE_A_ONLY_FINDING backed strictly by A.")
            self.assertEqual(entry.get("finding_source_refs"), ["gxa_A"])
            self.assertNotIn("secret_B", json.dumps(hdr))
            self.assertNotIn("SECRET_B", json.dumps(hdr))
            self.assertNotIn("gxa_B", json.dumps(hdr))

            # 2) Cursor cutoff: at through_cursor=11, mod_mixed (event_id=12) MUST NOT appear!
            hdr_early = seat_routing.build_pinned_handoff_header(
                db, rid, "module:mod_reader_open", brief_a_only, through_cursor=11
            )
            self.assertEqual(hdr_early["signed_module_handoffs"], [])

            # 3) Isolated requester sees ZERO sibling reports
            hdr_iso = seat_routing.build_pinned_handoff_header(
                db, rid, "module:mod_reader_iso", brief_a_only, through_cursor=20
            )
            self.assertEqual(hdr_iso["signed_module_handoffs"], [])

            # 4) Different goal_version requester (gv=2) sees ZERO gv=1 sibling reports
            hdr_gv2 = seat_routing.build_pinned_handoff_header(
                db, rid, "module:mod_reader_gv2", {**brief_a_only, "goal_version": 2}, through_cursor=20
            )
            self.assertEqual(hdr_gv2["signed_module_handoffs"], [])

            # 5) Reader with BOTH {A, B} DOES see mod_ab_only & mod_mixed, still NOT mod_iso_author
            hdr_ab = seat_routing.build_pinned_handoff_header(
                db,
                rid,
                "module:mod_reader_open",
                {**brief_a_only, "evidence_refs": ["gxa_A", "gxa_B"]},
                through_cursor=20,
            )
            self.assertEqual(
                {h["module_instance_id"] for h in hdr_ab["signed_module_handoffs"]},
                {"mod_ab_only", "mod_mixed"},
            )

            # 6) Codex G-226 #3: single-artifact provenance pointer (upstream_report_refs) is NEVER
            #    elevated into a whole-report grant bypassing isolation or goal_version!
            hdr_open_iso_hint = seat_routing.build_pinned_handoff_header(
                db,
                rid,
                "module:mod_reader_open",
                brief_a_only,
                through_cursor=20,
                upstream_report_refs=["gxa_rep_iso"],
            )
            self.assertEqual([h["module_instance_id"] for h in hdr_open_iso_hint["signed_module_handoffs"]], ["mod_mixed"])
            self.assertNotIn("ISOLATED_MODULE_FINDING", json.dumps(hdr_open_iso_hint))

            hdr_iso_hint = seat_routing.build_pinned_handoff_header(
                db,
                rid,
                "module:mod_reader_iso",
                brief_a_only,
                through_cursor=20,
                upstream_report_refs=["gxa_rep_mixed"],
            )
            self.assertEqual(hdr_iso_hint["signed_module_handoffs"], [])

            hdr_gv2_hint = seat_routing.build_pinned_handoff_header(
                db,
                rid,
                "module:mod_reader_gv2",
                {**brief_a_only, "goal_version": 2},
                through_cursor=20,
                upstream_report_refs=["gxa_rep_mixed"],
            )
            self.assertEqual(hdr_gv2_hint["signed_module_handoffs"], [])

            # Contrast: true explicit whole-report grant (report_ref directly in evidence_refs)
            # preserves explicit grant semantics while STILL trimming ungranted B!
            hdr_explicit_grant = seat_routing.build_pinned_handoff_header(
                db,
                rid,
                "module:mod_reader_open",
                {**brief_a_only, "evidence_refs": ["gxa_A", "gxa_rep_mixed"]},
                through_cursor=20,
            )
            self.assertEqual([h["module_instance_id"] for h in hdr_explicit_grant["signed_module_handoffs"]], ["mod_mixed"])
            self.assertIn("gxa_rep_mixed", hdr_explicit_grant["pinned_evidence_refs"])
            self.assertNotIn("SECRET_B", json.dumps(hdr_explicit_grant))
            self.assertNotIn("secret_B", json.dumps(hdr_explicit_grant))

            # End-to-end v62_modules._brief contrast: delegating a single artifact produced by an
            # isolated module (with publication.report_ref='gxa_rep_iso') MUST NOT leak the isolated
            # report, whereas explicitly granting 'gxa_rep_mixed' in input_refs DOES include it!
            from gx_core.p0 import v62_modules

            a_sha = db.execute("SELECT sha256 FROM artifacts WHERE artifact_ref='gxa_A'").fetchone()[0]
            rep_mixed_sha = db.execute("SELECT sha256 FROM artifacts WHERE artifact_ref='gxa_rep_mixed'").fetchone()[0]
            lead_tid = db.execute("SELECT parent_task_id FROM v62_modules WHERE module_instance_id='mod_ab_only'").fetchone()[0]
            lead_ctx = db.execute("SELECT parent_context_ref FROM v62_modules WHERE module_instance_id='mod_ab_only'").fetchone()[0]
            with store.transaction(db, transaction_owner="Test", operation="brief_contrast", run_id=rid) as tx:
                # Raise event cursor >= 20 so reports at event_id 10..14 are <= module_head
                for i in range(20):
                    store.append_event(tx, run_id=rid, actor="GX", kind="test.tick", subject_kind="run", subject_id=rid, payload={"i": i})
                tx.execute(
                    "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                    "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                    "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                    "VALUES('mod_single_iso_art',?,'module:mod_single_iso_art','br_s_iso','m','1',1,2,'f','d','OPEN',?,?,"
                    "'ok_s_iso','sha','{}',?,'gxb_s','{}',?,'[]')",
                    (
                        rid,
                        lead_tid,
                        lead_ctx,
                        ids.canonical_json({"input_refs": ["gxa_A"], "capabilities": [], "tools": ["gx_submit_module_report"]}),
                        ids.canonical_json({
                            "module_id": "m",
                            "module_version": "1",
                            "materials": [{"artifact_ref": "gxa_A", "sha256": a_sha, "name": "a.json", "role": "data",
                                           "publication": {"report_ref": "gxa_rep_iso"}}],
                            "capabilities": [],
                            "goal": "Isolation study",
                            "intent": {"objective": "Isolation study"},
                            "instructions": "Inspect authorized materials.",
                        }),
                    ),
                )
                tx.execute(
                    "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                    "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                    "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                    "VALUES('mod_whole_rep_grant',?,'module:mod_whole_rep_grant','br_w_rep','m','1',1,2,'f','d','OPEN',?,?,"
                    "'ok_w_rep','sha','{}',?,'gxb_s','{}',?,'[]')",
                    (
                        rid,
                        lead_tid,
                        lead_ctx,
                        ids.canonical_json({"input_refs": ["gxa_A", "gxa_rep_mixed"], "capabilities": [], "tools": ["gx_submit_module_report"]}),
                        ids.canonical_json({
                            "module_id": "m",
                            "module_version": "1",
                            "materials": [
                                {"artifact_ref": "gxa_A", "sha256": a_sha, "name": "a.json", "role": "data"},
                                {"artifact_ref": "gxa_rep_mixed", "sha256": rep_mixed_sha, "name": "rep-mixed.json", "role": "report"},
                            ],
                            "capabilities": [],
                            "goal": "Isolation study",
                            "intent": {"objective": "Isolation study"},
                            "instructions": "Inspect authorized materials.",
                        }),
                    ),
                )
            single_row = db.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_single_iso_art'").fetchone()
            single_brief = v62_modules._brief(db, single_row, [], ())
            self.assertNotIn("ISOLATED_MODULE_FINDING", json.dumps(single_brief["pinned_handoff_header"]))
            self.assertEqual([h["module_instance_id"] for h in single_brief["pinned_handoff_header"]["signed_module_handoffs"]], ["mod_mixed"])

            whole_row = db.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_whole_rep_grant'").fetchone()
            whole_brief = v62_modules._brief(db, whole_row, [], ())
            self.assertEqual([h["module_instance_id"] for h in whole_brief["pinned_handoff_header"]["signed_module_handoffs"]], ["mod_mixed"])
            self.assertIn("gxa_rep_mixed", whole_brief["pinned_handoff_header"]["pinned_evidence_refs"])
            self.assertNotIn("SECRET_B", json.dumps(whole_brief["pinned_handoff_header"]))


if __name__ == "__main__":
    unittest.main()
