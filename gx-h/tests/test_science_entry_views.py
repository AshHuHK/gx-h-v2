"""Check method hints against admission, and the two readings of the same saved research."""
from copy import deepcopy
from dataclasses import replace
import json
import re
import shutil
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, harness_policy, research_page, v624_operations, v62_lead, v6_jobs, v6_native
from tests import test_phase1_operations as ops
from tests.test_v62_outputs import package_digest, plugin_cli


class MethodCards(unittest.TestCase):
    def test_companion_cannot_relax_a_fixed_port(self):
        ops.RequestIdentity.start(self, ("readings", "control"))
        card, = [c for c in catalog_index.installed_methods() if c["capability_version"] == ops.COMPARE]
        tax = {k: card[k] for k in ("capability_version", "provider", "portable_sha256", "provider_sha256")}
        tax.update(optional_input_roles=["control"])
        (config.CONFIG_DIR / "method_card_taxonomy.json").write_text(json.dumps({"entries": [tax]}))
        root_row = dict(self.db.execute("SELECT * FROM p0_roots").fetchone())
        brief = v6_native.brief(root_row)
        bound_tools = v6_native.lead_tool_names(brief, conn=self.db, run_id=self.run)
        inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])["inputs"]
        result = catalog_index.query(
            self.db, self.run, brief, {"kind": "method", "reference": ops.COMPARE}, inputs,
            available_tools=bound_tools,
        )
        with self.assertRaises(SchemaInvalid) as err:
            ops.v6_decisions.adopt(self.db, **self.call, decision=ops.draft(ops.node([dict(role="readings", ref=self.a)])))
        self.assertEqual(err.exception.details["field"], "ops[0].inputs")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
        self.assertTrue(result["input_slot_specs"][1]["required"])
        self.assertNotIn("control", result["spec"].get("optional_input_roles", ()))
        self.assertEqual(result["dispatch_example"]["inputs"][1]["ref"], "<artifact_ref:control>")

    def test_broken_describe_hook_on_one_card_does_not_block_other_provider(self):
        """G-208 #1: a failing hooks.describe on one provider cannot crash catalog lookup for another."""
        ops.RequestIdentity.start(self, ("readings", "control"))
        other = shutil.copytree(self.tmp / "plugin", self.tmp / "other_provider")
        for name in ("series.json", "gx_plugin.json", "compare.json"):
            p = other / name
            p.write_text(p.read_text().replace("org.example.instrument-series", "org.example.other-series"))
        plugin_cli._install(
            other,
            package_digest(other),
            config.HARNESS_ROOT / "plugins/installed",
            config.CONFIG_DIR / "workflow_packages.json",
        )
        catalog_index._installed.cache_clear()
        self.addCleanup(catalog_index._installed.cache_clear)
        orig_bootstrap = catalog_index.loader.bootstrap

        def bad_describe(cap):
            raise ValueError(f"broken describe for {cap}")

        def bootstrap_with_broken_describe(*args, **kwargs):
            loaded = orig_bootstrap(*args, **kwargs)
            updated = {}
            for pin, pkg in loaded.plugins.items():
                if pin.id == "org.example.instrument-series" and ops.COMPARE in catalog_index.goal._methods(pkg):
                    gm = dict(pkg.contributions.goal_methods)
                    gm[ops.COMPARE] = SimpleNamespace(
                        bind=lambda *a, **kw: None,
                        describe=bad_describe,
                        validate=None,
                    )
                    pkg = replace(pkg, contributions=replace(pkg.contributions, goal_methods=MappingProxyType(gm)))
                updated[pin] = pkg
            return replace(loaded, plugins=MappingProxyType(updated))

        with patch.object(catalog_index.loader, "bootstrap", side_effect=bootstrap_with_broken_describe):
            card, = [
                c for c in catalog_index.installed_methods()
                if c["capability_version"] == ops.COMPARE and c["provider"] == "org.example.instrument-series@1.0.0"
            ]
            tax = {k: card[k] for k in ("capability_version", "provider", "portable_sha256", "provider_sha256")}
            tax.update(optional_input_roles=["control"])
            (config.CONFIG_DIR / "method_card_taxonomy.json").write_text(json.dumps({"entries": [tax]}))
            catalog_index._installed.cache_clear()
            brief = v6_native.brief(dict(self.db.execute("SELECT * FROM p0_roots").fetchone()))
            inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])["inputs"]
            other_card = catalog_index.query(
                self.db,
                self.run,
                brief,
                {"kind": "method", "reference": ops.COMPARE, "provider": "org.example.other-series@1.0.0"},
                inputs,
            )
        self.assertEqual(other_card["provider"], "org.example.other-series@1.0.0")
        self.assertEqual([s["role"] for s in other_card["input_slot_specs"]], ["readings", "control"])
        self.assertTrue(all(s["required"] for s in other_card["input_slot_specs"]))

    def test_new_contract_fixed_port_cannot_be_relaxed_by_companion_in_catalog_or_dispatch(self):
        """G-209: on the same new-contract card, companion optional_input_roles cannot relax a fixed slot in catalog or dispatch."""
        ops.RequestIdentity.start(self, ("readings", "reference", "control"))
        catalog_index._installed.cache_clear()
        self.addCleanup(catalog_index._installed.cache_clear)
        contract = {"version": "sensor.ref/1", "target_role": "readings", "criteria_role": "reference"}

        def bind_fn(ctx, cap, refs, params):
            return {"readings": refs[0], "reference": refs[1], "control": refs[2]}, params

        hook = SimpleNamespace(
            bind=bind_fn,
            describe=lambda cap: {"required_governed_roles": ["readings", "reference"]},
            science_contract=lambda cap: dict(contract),
            validate=None,
        )
        orig_bootstrap = catalog_index.loader.bootstrap

        def bootstrap_with_new_contract(*args, **kwargs):
            loaded = orig_bootstrap(*args, **kwargs)
            updated = {}
            for pin, pkg in loaded.plugins.items():
                if ops.COMPARE in catalog_index.goal._methods(pkg):
                    gm = dict(pkg.contributions.goal_methods)
                    gm[ops.COMPARE] = hook
                    pkg = replace(pkg, contributions=replace(pkg.contributions, goal_methods=MappingProxyType(gm)))
                updated[pin] = pkg
            return replace(loaded, plugins=MappingProxyType(updated))

        with patch.object(catalog_index.loader, "bootstrap", side_effect=bootstrap_with_new_contract), \
             patch.object(v624_operations.goal_plugins, "method", return_value=hook):
            card, = [c for c in catalog_index.installed_methods() if c["capability_version"] == ops.COMPARE]
            tax = {k: card[k] for k in ("capability_version", "provider", "portable_sha256", "provider_sha256")}
            tax.update(optional_input_roles=["reference"])
            (config.CONFIG_DIR / "method_card_taxonomy.json").write_text(json.dumps({"entries": [tax]}))
            catalog_index._installed.cache_clear()
            root_row = dict(self.db.execute("SELECT * FROM p0_roots").fetchone())
            brief = v6_native.brief(root_row)
            bound_tools = v6_native.lead_tool_names(brief, conn=self.db, run_id=self.run)
            inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])["inputs"]
            result = catalog_index.query(
                self.db, self.run, brief, {"kind": "method", "reference": ops.COMPARE}, inputs,
                available_tools=bound_tools,
            )
            with self.assertRaises(SchemaInvalid) as err:
                ops.v6_decisions.adopt(
                    self.db, **self.call,
                    decision=ops.draft(ops.node([dict(role="readings", ref=self.a), dict(role="control", ref=self.b)])),
                )
        # Catalog and dispatch agree on the exact same card: reference remains required and missing from inputs.
        self.assertTrue(result["input_slot_specs"][1]["required"])
        self.assertFalse(result["input_slot_specs"][1]["optional"])
        self.assertNotIn("reference", result["spec"].get("optional_input_roles", ()))
        self.assertEqual(result["dispatch_example"]["inputs"][1]["ref"], "<artifact_ref:reference>")
        self.assertEqual(result["input_coverage"].get("status"), "needs_mapping")
        self.assertIn("reference", result["input_coverage"].get("missing_required_roles", ()))
        self.assertEqual(err.exception.details["reason"], "prerequisite_missing")
        self.assertEqual(err.exception.details["prerequisite_receipt"]["missing_prerequisite"]["role"], "reference")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_builtin_attached_new_contract_cannot_be_relaxed_by_companion_in_catalog_or_dispatch(self):
        """G-214: a plugin attaching a builtin capability with bind + science_contract shares the same slot filter."""
        ops.RequestIdentity.start(self, ("readings", "control"))
        catalog_index._installed.cache_clear()
        self.addCleanup(catalog_index._installed.cache_clear)
        builtin_pkg = self.tmp / "builtin_grid_plugin"
        builtin_pkg.mkdir()
        base_manifest = json.loads((self.tmp / "plugin" / "gx_plugin.json").read_bytes())
        base_manifest["id"] = "org.example.builtin-grid"
        base_manifest["version"] = "1.0.0"
        base_manifest["entrypoint"] = "plugin:register"
        base_manifest["extensions"] = [
            {"id": "fixture-grid", "contract": "capability", "version": "1.0"},
            {"id": "fixture-grid-method", "contract": "goal_method", "version": "1.0"},
        ]
        (builtin_pkg / "gx_plugin.json").write_text(json.dumps(base_manifest))
        (builtin_pkg / "plugin.py").write_text(
            "def _bind(ctx, cap, refs, params):\n"
            "    return ({'grid': refs[0]} if refs else {}), params\n"
            "def _contract(cap):\n"
            "    return {}\n"
            "def register(ctx):\n"
            "    ctx.capabilities.add_manifest('fixture-grid@1')\n"
            "    ctx.goal_methods.register('fixture-grid@1', bind=_bind, science_contract=_contract)\n"
        )
        plugin_cli._install(
            builtin_pkg,
            package_digest(builtin_pkg),
            config.HARNESS_ROOT / "plugins/installed",
            config.CONFIG_DIR / "workflow_packages.json",
        )
        catalog_index._installed.cache_clear()
        card, = [
            c for c in catalog_index.installed_methods()
            if c["capability_version"] == "fixture-grid@1" and c["provider"] == "org.example.builtin-grid@1.0.0"
        ]
        tax = {k: card[k] for k in ("capability_version", "provider", "portable_sha256", "provider_sha256")}
        tax.update(optional_input_roles=["grid"])
        (config.CONFIG_DIR / "method_card_taxonomy.json").write_text(json.dumps({"entries": [tax]}))
        catalog_index._installed.cache_clear()
        from contextlib import closing
        from gx_core.persistence import store as gx_store
        with closing(gx_store.open_store(self.tmp / "builtin.db")) as bdb:
            run = ops.v6_goal.start(
                bdb,
                {
                    "mode": "goal",
                    "project": "builtin-slot-symmetry",
                    "research_effort": "quick",
                    "objective": "Check builtin slot symmetry",
                    "harness_policy": harness_policy.VERSION,
                    "capabilities": ["fixture-grid@1"],
                    "plugins": ["org.example.builtin-grid@1.0.0"],
                    "input_files": [],
                },
                run_key="builtin-slot-symmetry",
                current=None,
            )["run_id"]
            call = ops.bind_native_fixture(bdb, run, self.tmp / "builtin_native")
            root_row = dict(bdb.execute("SELECT * FROM p0_roots WHERE run_id=?", (run,)).fetchone())
            brief = v6_native.brief(root_row)
            inputs = json.loads(bdb.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["inputs"]
            result = catalog_index.query(bdb, run, brief, {"kind": "method", "reference": "fixture-grid@1"}, inputs)
            node = dict(ops.node([]), node="local:grid1", capability="fixture-grid@1")
            with self.assertRaises(SchemaInvalid) as err:
                ops.v6_decisions.adopt(bdb, **call, decision=ops.draft(node))
            jobs_count = bdb.execute("SELECT count(*) FROM jobs WHERE run_id=?", (run,)).fetchone()[0]
        self.assertTrue(result["input_slot_specs"][0]["required"])
        self.assertFalse(result["input_slot_specs"][0]["optional"])
        self.assertNotIn("grid", result["spec"].get("optional_input_roles", ()))
        self.assertEqual(result["input_coverage"].get("status"), "no_visible_materials")
        self.assertIn("grid", result["input_coverage"].get("missing_required_roles", ()))
        self.assertEqual(err.exception.details["reason"], "prerequisite_missing")
        self.assertEqual(err.exception.details["prerequisite_receipt"]["missing_prerequisite"]["role"], "grid")
        self.assertEqual(jobs_count, 0)

    def test_declared_contract_never_pads_target_into_criteria_at_bind_or_run(self):
        """G-204 / G-207 / G-208: new declared_contract plugins never pad target into criteria (no self-comparison)."""
        ops.RequestIdentity.start(self, ("readings", "control"))
        assets = ArtifactService(self.db)
        ref1 = assets.publish_bytes(
            namespace=self.run + "/refs", rel_path="ref1.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"value": 2.0}).encode(), provenance={},
        ).artifact_ref
        ref2 = assets.publish_bytes(
            namespace=self.run + "/refs", rel_path="ref2.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"value": 9.0}).encode(), provenance={},
        ).artifact_ref
        reading = assets.publish_bytes(
            namespace=self.run + "/refs", rel_path="reading.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"value": 6.0}).encode(), provenance={},
        ).artifact_ref
        method = {
            "capability_id": "sensor-check",
            "version": "1",
            "method_card": {},
            "inputs": ["readings", "reference", "control"],
            "outputs": [],
            "entry": {"argv_template": ["run", "{in.readings}", "{in.reference}", "{in.control}", "{out.dir}"]},
        }
        contract = {"version": "sensor.ref/1", "target_role": "readings", "criteria_role": "reference"}

        def bind_fn(ctx, cap, refs, params):
            return {"readings": refs[0], "reference": refs[1], "control": refs[2]}, params

        provider = SimpleNamespace(
            bind=bind_fn,
            describe=lambda cap: {"required_governed_roles": ["readings", "reference"]},
            science_contract=lambda cap: dict(contract),
        )
        with patch.object(v624_operations, "_manifest_for_cap", return_value=method), \
             patch.object(v624_operations.goal_plugins, "method", return_value=provider), \
             patch.object(v6_jobs.goal_plugins, "method", return_value=provider):
            omitted_op = {"capability": "sensor-check@1", "inputs": [
                {"role": "readings", "ref": reading},
                {"role": "control", "ref": self.b},
            ]}
            with self.assertRaises(SchemaInvalid) as err:
                v624_operations._normalize_named_inputs(self.db, self.run, omitted_op, 0)
            self.assertEqual(err.exception.details["reason"], "missing_input_role")
            self.assertEqual(err.exception.details["role"], "reference")

            outcomes = []
            for ref in (ref1, ref2):
                op = {"capability": "sensor-check@1", "inputs": [
                    {"role": "readings", "ref": reading},
                    {"role": "reference", "ref": ref},
                    {"role": "control", "ref": self.b},
                ]}
                ordered_refs, _, _ = v624_operations._normalize_named_inputs(self.db, self.run, op, 0)
                sc = {}
                bound, _ = v6_jobs.bind_inputs(
                    self.db, self.run, "sensor-check@1", {"manifest": method}, ordered_refs, {},
                    writable=True, science_contract=sc,
                )
                measured = assets.read_json(bound["readings"])["value"]
                limit = assets.read_json(bound["reference"])["value"]
                outcomes.append((bound["reference"], sc["criteria_sha256"], measured - limit, measured >= limit))

        self.assertNotEqual(outcomes[0][0], outcomes[1][0])
        self.assertNotEqual(outcomes[0][1], outcomes[1][1])
        self.assertEqual((outcomes[0][2], outcomes[0][3]), (4.0, True))
        self.assertEqual((outcomes[1][2], outcomes[1][3]), (-3.0, False))

    def test_legacy_compatibility_padding_end_to_end_matches_explicit_criteria_and_detects_change(self):
        """G-204 / G-207 / G-208: legacy compatibility adapter pads spec->criteria without self-comparing readings."""
        ops.RequestIdentity.start(self, ("readings", "control"))
        assets = ArtifactService(self.db)
        reading = assets.publish_bytes(
            namespace=self.run + "/legacy", rel_path="reading.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"value": 6.0}).encode(), provenance={},
        ).artifact_ref
        spec = assets.publish_bytes(
            namespace=self.run + "/legacy", rel_path="spec.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"schema": "instrument.spec/1", "criteria": {"limit": 5.0}}).encode(), provenance={},
        ).artifact_ref
        crit_same = assets.publish_bytes(
            namespace=self.run + "/legacy", rel_path="crit_same.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"schema": "instrument.criteria/1", "limit": 5.0}).encode(), provenance={},
        ).artifact_ref
        crit_tight = assets.publish_bytes(
            namespace=self.run + "/legacy", rel_path="crit_tight.json", kind="json", run_id=self.run,
            actor="test", origin="INGEST", media_type="application/json",
            data=json.dumps({"schema": "instrument.criteria/1", "limit": 10.0}).encode(), provenance={},
        ).artifact_ref
        method = {
            "capability_id": "legacy-sensor",
            "version": "1",
            "method_card": {},
            "inputs": ["readings", "spec", "criteria", "control"],
            "outputs": [],
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {"criteria": {"default_from": "spec"}},
                },
            },
            "entry": {"argv_template": ["run", "{in.readings}", "{in.spec}", "{in.criteria}", "{in.control}", "{out.dir}"]},
        }
        compat = {"version": "legacy.sensor/1", "target_role": "spec", "criteria_role": "criteria"}

        def bind_fn(ctx, cap, refs, params):
            return {"readings": refs[0], "spec": refs[1], "criteria": refs[2], "control": refs[3]}, params

        provider = SimpleNamespace(
            bind=bind_fn,
            describe=lambda cap: {"required_governed_roles": ["spec", "criteria"]},
            science_contract=None,
        )

        def eval_bound(bound):
            val = assets.read_json(bound["readings"])["value"]
            crit_doc = assets.read_json(bound["criteria"])
            limit = crit_doc["criteria"]["limit"] if crit_doc.get("schema") == "instrument.spec/1" else crit_doc["limit"]
            return val - limit, val >= limit

        with patch.object(v624_operations, "_manifest_for_cap", return_value=method), \
             patch.object(v624_operations.goal_plugins, "method", return_value=provider), \
             patch.object(v6_jobs.goal_plugins, "method", return_value=provider), \
             patch("adapters.scientific.method_contracts.compatible_contract", return_value=compat):
            cases = {}
            for label, inp in (
                ("omitted", [{"role": "readings", "ref": reading}, {"role": "spec", "ref": spec}, {"role": "control", "ref": self.b}]),
                ("explicit_same", [{"role": "readings", "ref": reading}, {"role": "spec", "ref": spec}, {"role": "criteria", "ref": crit_same}, {"role": "control", "ref": self.b}]),
                ("explicit_tight", [{"role": "readings", "ref": reading}, {"role": "spec", "ref": spec}, {"role": "criteria", "ref": crit_tight}, {"role": "control", "ref": self.b}]),
            ):
                ordered_refs, _, named = v624_operations._normalize_named_inputs(
                    self.db, self.run, {"capability": "legacy-sensor@1", "inputs": inp}, 0
                )
                sc = {}
                bound, _ = v6_jobs.bind_inputs(
                    self.db, self.run, "legacy-sensor@1", {"manifest": method}, ordered_refs, {},
                    writable=True, science_contract=sc,
                )
                delta, passed = eval_bound(bound)
                cases[label] = dict(bound=bound, named=named, criteria_sha=sc["criteria_sha256"], delta=delta, passed=passed)

        # Readings is never substituted into criteria; omitted reads spec's embedded rule and matches explicit_same.
        self.assertEqual(cases["omitted"]["bound"]["criteria"], spec)
        self.assertNotEqual(cases["omitted"]["bound"]["criteria"], reading)
        self.assertEqual((cases["omitted"]["delta"], cases["omitted"]["passed"]), (1.0, True))
        self.assertEqual((cases["explicit_same"]["delta"], cases["explicit_same"]["passed"]), (1.0, True))
        self.assertEqual((cases["explicit_tight"]["delta"], cases["explicit_tight"]["passed"]), (-4.0, False))
        self.assertEqual(len({c["criteria_sha"] for c in cases.values()}), 3)


def prediction(i):
    return dict(observable="/reading", measurement_schema="instrument/1", threshold=5, operator="ge",
                external_endpoint=dict(instrument="sensor", selection=f"station-{i}", unit="C"))


def items(n):
    return [dict(statement="Check", prediction=prediction(i), registration={"event_id": i},
                 classification="prospective", assessments=[dict(direction="opposed" if i else "supported")])
            for i in reversed(range(n))]


def example():
    return dict(goal="Instrument study", closure=dict(closed_event=99, committed_event=98),
                final_decision=dict(rendered=dict(reason="Inconclusive", rationale="Different windows")),
                materials=[], jobs=[], post_read_actions=[], rejected_decisions=[], predictions=items(8),
                execution_summary=dict(execution_status="jobs_executed", executed_jobs_count=4, succeeded_jobs_count=4),
                evidence_support={"support_class": "executed_supported"})


class EvidencePresentation(unittest.TestCase):
    def test_full_page_shows_all_original_rules_in_order_without_changing_any_judgment(self):
        case = example()
        orig = deepcopy(case)
        page = research_page.page(case)
        self.assertEqual(case, orig)
        self.assertEqual(re.findall(r"^\| (\d+) · ", page, re.M), [str(i) for i in range(8)])
        self.assertIn("Supported", page)
        self.assertIn("Inconclusive", page)
        self.assertEqual(page.count("≥ 5 C"), 8)
        self.assertNotIn("See the full record.", page)

    def test_closure_category_is_separate_from_the_interpretation(self):
        case = example()
        for lang, label in [("en", "Closure category"), ("zh", "结算类别")]:
            case["presentation"] = {"language": lang}
            page = research_page.page(case)
            self.assertIn(label, page)
            self.assertIn("executed_supported", page)
            self.assertIn("Inconclusive", page)
        case["presentation"] = {"language": "en"}
        case["execution_summary"].update(execution_status="all_jobs_failed_technically", succeeded_jobs_count=0,
                                         technical_failure_jobs_count=4)
        self.assertIn("UNASSESSED", research_page.page(case))
        del case["execution_summary"]
        self.assertNotIn("executed_supported", research_page.page(case))

    def overview(self):
        claims = [dict(claim_revision_id=f"c{r['registration']['event_id']}", scope="observed",
                       maturity=dict(**r["assessments"][0], stage="tested", results=[],
                                     registration=dict(prediction=r["prediction"]))) for r in items(8)]
        return v62_lead._prediction_overview(dict(scope="run", harness_policy=harness_policy.VERSION, claims=claims))

    def test_do_not_collapse_external_qualifiers_or_create_reading_rights(self):
        view, rows = self.overview()
        v62_lead._fit_predictions(view, rows, 8000)
        page = research_page.page(example())
        for row in view["checks"]:
            number = int(row["claim_revision_id"][1:])
            self.assertEqual(row.get("external_endpoint"), prediction(number)["external_endpoint"])
            self.assertIn(f"station-{number}", page)
            self.assertNotIn("metric_ref", row)
            self.assertNotIn("comparison_value", row)

    def test_a_tight_overview_shows_contrary_directions_even_with_a_large_first_row(self):
        view, rows = self.overview()
        rows[0][0]["decision_scope"] = "x" * 2000
        positive, = [r for r, _ in rows if r["direction"] == "supported"]
        negative = rows[1][0]
        limit = v62_lead._size(dict(view, shown=2, checks=[positive, negative]))
        v62_lead._fit_predictions(view, rows, limit)
        self.assertLessEqual(v62_lead._size(view), limit)
        self.assertEqual(view["directions"], {"opposed": 7, "supported": 1})
        self.assertEqual([r["direction"] for r in view["checks"]], ["opposed", "supported"])

    def test_external_endpoint_unit_preserved_without_threshold_and_no_dangling_separator(self):
        no_threshold = dict(
            statement="Drift check",
            prediction=dict(operator="ge", observable="/reading", external_endpoint=dict(unit="C")),
            registration={"event_id": 1},
            classification="prospective",
            assessments=[dict(direction="undetermined")],
        )
        only_unit_with_rule = dict(
            statement="Bias check",
            prediction=dict(operator="ge", threshold=5, external_endpoint=dict(unit="C")),
            registration={"event_id": 2},
            classification="prospective",
            assessments=[dict(direction="supported")],
        )
        t1 = research_page._target(no_threshold, zh=False)
        t2 = research_page._target(only_unit_with_rule, zh=False)
        self.assertIn("unit=C", t1)
        self.assertEqual(t2, "Bias check (≥ 5 C)")
        self.assertFalse(t2.endswith(" · "))

    def test_full_page_includes_block_thresholds_beyond_sixth_prediction(self):
        case = example()
        case["predictions"][0]["prediction"] = dict(
            operator="eq",
            threshold=0,
            method=dict(
                metric_id="missed_present",
                parameters=dict(endpoint="rmsd_A", effect_minimum=1.5, zero_limit=0.5, minimum_evaluable=4),
            ),
        )
        page = research_page.page(case)
        self.assertIn("RMSD 1.5 Å/0.5 Å (≥4)", page)

    def test_three_block_threshold_groups_beyond_sixth_retain_all_by_event_id(self):
        """G-208 #2: adding a 3rd threshold group on prediction #7 never erases the first 2 groups."""
        case = example()
        # predictions in example() have event_id 7..0; attach 2 rules in events 1, 2 and a 3rd rule in event 7.
        by_id = {p["registration"]["event_id"]: p for p in case["predictions"]}
        by_id[1]["prediction"] = dict(
            operator="eq", threshold=0,
            method=dict(metric_id="missed_present", parameters=dict(endpoint="rmsd_A", effect_minimum=1.5, zero_limit=0.5, minimum_evaluable=4)),
        )
        by_id[2]["prediction"] = dict(
            operator="eq", threshold=0,
            method=dict(metric_id="missed_present", parameters=dict(endpoint="angle_deg", effect_minimum=15, zero_limit=5, minimum_evaluable=4)),
        )
        by_id[7]["prediction"] = dict(
            operator="eq", threshold=0,
            method=dict(metric_id="missed_present", parameters=dict(endpoint="rmsd_A", effect_minimum=2.0, zero_limit=0.8, minimum_evaluable=6)),
        )
        for lang, expected in (
            ("en", "1: RMSD 1.5 Å/0.5 Å (≥4); 2: angle 15°/5° (≥4); 7: RMSD 2.0 Å/0.8 Å (≥6)."),
            ("zh", "1: RMSD 1.5 Å/0.5 Å (≥4); 2: 角度 15°/5° (≥4); 7: RMSD 2.0 Å/0.8 Å (≥6)."),
        ):
            case["presentation"] = {"language": lang}
            page = research_page.page(case)
            self.assertIn(expected, page)
