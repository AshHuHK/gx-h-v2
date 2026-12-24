"""Step 14 (Phase 2) acceptance tests: public recipe projection, read-only slice_steps,
project_drafts CLI, pre-tx transform_runtime hint + ORIGIN_UNPROVEN, and 1.0.1 retirement.
"""
from __future__ import annotations

import ast
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config, contracts
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    catalog_resources,
    cli as p0_cli,
    derived_handoff,
    harness_policy,
    pi_method_scope,
    pi_quantities,
    project_drafts,
    python_transform,
    recipe_views,
    v6_decisions,
    v6_native,
    v6_recipes,
    v62_catalog,
    v62_modules,
    v62_native,
    v62_sources,
)
from gx_core.plugins import cli as plugin_cli, static_catalog_index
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
STEP14_BASE_COMMIT = "b9ec8af90d4099cd64c819503dad58e357d7b77b"
STEP14_FINAL_COMMIT = "1b3c38eb818492e7be136107a1faec9ed6776269"
STEP14_CORE_LOC_CEILING = 550


def _func_source(source: str, name: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"Function {name!r} not found")


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=REPO_ROOT, text=True)


def _run_cli(*argv: str, expect_ok: bool = True, extra_env: dict[str, str] | None = None) -> dict:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{HARNESS_ROOT}:{REPO_ROOT}", **(extra_env or {})}
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "gx_core.p0.cli", *argv],
        cwd=HARNESS_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if expect_ok:
        assert proc.returncode == 0, f"cli failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout)
    assert proc.returncode != 0, f"cli unexpectedly succeeded: {proc.stdout}"
    return {"returncode": proc.returncode, "stderr": proc.stderr, "stdout": proc.stdout}


def _strip_descriptions(obj):
    if isinstance(obj, dict):
        return {k: _strip_descriptions(v) for k, v in obj.items() if k != "description"}
    if isinstance(obj, list):
        return [_strip_descriptions(v) for v in obj]
    return obj


def _make_synthetic_recipe_definition(
    *,
    title: str = "Audit Meter Balance",
    gate_equals: object = True,
    step_params: dict | None = None,
    role_order: list[str] | None = None,
    join_port_slot: str = "clock",
    join_alt_kind: str = "module",
    join_alt_target: str = "mod_a",
    join_alt_out: str = "report",
    include_hidden_child: bool = True,
    cap: str = METER_BALANCE_CAP,
    method_digest: str = "a" * 64,
    provider_id: str = "org.gx.meter-energy-audit",
    provider_ver: str = "1.0.0",
    provider_sha: str = "b" * 64,
) -> dict:
    roles = role_order if role_order is not None else ["telemetry_series", "meter_spec"]
    inputs_list = (
        [{"step": "A", "output": "telemetry_series.json"}, {"input": "spec_e"}]
        if roles == ["telemetry_series", "meter_spec"]
        else [{"input": "spec_e"}, {"step": "A", "output": "telemetry_series.json"}]
    )
    return {
        "schema": "gx.research-recipe/4",
        "title": title,
        "source_run_id": "PRIVATE_RUN_TOKEN_991",
        "inputs": {
            "raw_a": {
                "kind": "run_input",
                "media_type": "application/json",
                "source_schema": "PRIVATE_SCHEMA_PROBE_771",
                "consumers": [{"step": "A", "input_index": 0, "role": "raw_telemetry"}],
            },
            "spec_e": {
                "kind": "run_input",
                "media_type": "application/json",
                "source_schema": "PRIVATE_SCHEMA_SPEC_772",
                "consumers": [{"step": "E", "input_index": 1, "role": "meter_spec"}],
            },
        },
        "method_pins": {METER_INGEST_CAP: "1" * 64, cap: method_digest},
        "provider_pins": {
            METER_INGEST_CAP: {"plugin": {"id": provider_id, "version": provider_ver, "sha256": provider_sha}},
            cap: {"plugin": {"id": provider_id, "version": provider_ver, "sha256": provider_sha}},
        },
        "steps": [
            {
                "slot": "E",
                "capability": cap,
                "method_digest": method_digest,
                "inputs": inputs_list,
                "input_role_order": roles,
                "outputs": [{"name": "balance.json", "kind": "file:json_report", "nature": "analysis"}],
                "depends_on": ["A"],
                "parameters": step_params if step_params is not None else {"secret_param": "PRIVATE_PARAM_PROBE_773"},
                "question": "PRIVATE_STEP_QUESTION_774",
                "evidence_gate": {
                    "producer_step": "A",
                    "source_input": "raw_a",
                    "source_role": "raw_telemetry",
                    "output_name": "telemetry_series.json",
                    "pointer": "/PRIVATE_GATE_POINTER_775",
                    "equals": gate_equals,
                    "require_lead_review": True,
                },
            },
            {
                "slot": "A",
                "capability": METER_INGEST_CAP,
                "method_digest": "1" * 64,
                "inputs": [{"input": "raw_a"}],
                "input_role_order": ["raw_telemetry"],
                "outputs": [{"name": "telemetry_series.json", "kind": "file:json_report", "nature": "observed"}],
                "depends_on": [],
                "parameters": {},
                "question": "PRIVATE_STEP_A_QUESTION_776",
            },
        ],
        "decision_point": {
            "step": "E",
            "output": "balance.json",
            "role": "run_lead",
            "event": "job_settled",
            "question": "PRIVATE_DECISION_QUESTION_777",
        },
        "macro": {
            "modules": [
                {
                    "slot": "mod_a",
                    "module_id": "data_inventory",
                    "module_version": "1",
                    "declaration_sha256": "c" * 64,
                    "question": "PRIVATE_MACRO_MOD_QUESTION_778",
                    "expected_delivery": "PRIVATE_MACRO_DELIVERY_779",
                    "sub_budget": {"api_calls": 9, "secret_note": "PRIVATE_BUDGET_780"},
                    "communication": {"channel": "PRIVATE_COMM_781"},
                    "inputs": [{"input": "raw_a"}],
                    "capabilities": [METER_INGEST_CAP],
                    "wake_on": ["job_settled"],
                }
            ],
            "join": {
                "mode": "all",
                "ports": [
                    {
                        "slot": join_port_slot,
                        "required": True,
                        "alternatives": [{join_alt_kind: join_alt_target, "output_name": join_alt_out}],
                    }
                ],
            },
            "decision_point": {
                "event": "join_outcome",
                "role": "run_lead",
                "question": "PRIVATE_MACRO_JOIN_QUESTION_782",
                "inspect": [join_port_slot],
            },
        },
        "children": (
            [
                {
                    "recipe": "visible-child@1",
                    "digest": "d" * 64,
                    "steps": {"s1": "A"},
                    "inputs": {"i1": "raw_a"},
                },
                {
                    "recipe": "PRIVATE_HIDDEN_CHILD_783@1",
                    "digest": "e" * 64,
                    "steps": {"s2": "E"},
                    "inputs": {"i2": "spec_e"},
                },
            ]
            if include_hidden_child
            else []
        ),
    }


class TestStep14Phase2(unittest.TestCase):
    def test_01_step14_guardrails_loc_budget_and_four_seat_menu_delta(self):
        """Hard guardrails (0 B contracts/draft_promoter/v6_recipes.instantiate, <=0 summary/lead,
        <=+550 gx_core LOC, 0 .pyc) & 4-seat real menu delta vs b9ec8af9 (ONLY slice_steps)."""
        # 1. Closed historical Step 14 range (b9ec8af9..1b3c38eb): frozen paths, slimmed files, & LOC ceiling
        step14_range = f"{STEP14_BASE_COMMIT}..{STEP14_FINAL_COMMIT}"
        for frozen in (
            "gx-h/contracts",
            "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
            "gx-h/gx_core/p0/v6_recipes.py",
            "gx-h/gx_core/persistence/schema.sql",
        ):
            diff = _git("diff", step14_range, "--", frozen)
            self.assertEqual(diff, "", f"Frozen path modified in Step 14: {frozen}")

        # 2. capability_summary.py and v62_lead.py each net <= 0 in closed Step 14 range
        for slim_path in ("gx-h/gx_core/p0/capability_summary.py", "gx-h/gx_core/p0/v62_lead.py"):
            ns = _git("diff", "--numstat", step14_range, "--", slim_path).strip()
            net = 0
            if ns:
                a, d, _ = ns.split("\t", 2)
                net = int(a) - int(d)
            self.assertLessEqual(net, 0, f"{slim_path} net LOC must be <= 0, got {net}")

        # 3. Cumulative gx_core/**/*.py net LOC <= 550 in closed Step 14 range
        numstat = _git("diff", "--numstat", step14_range, "--", ":(glob)gx-h/gx_core/**/*.py")
        added, deleted = 0, 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        net_core = added - deleted
        self.assertLessEqual(
            net_core,
            STEP14_CORE_LOC_CEILING,
            f"gx_core net LOC +{added}/-{deleted} = {net_core} exceeds ceiling {STEP14_CORE_LOC_CEILING}",
        )

        # 3b. Historical Step 14 closed-range guardrail: v6_recipes.instantiate remained untouched in Step 14
        base_recipes_src = _git("show", f"{STEP14_BASE_COMMIT}:gx-h/gx_core/p0/v6_recipes.py")
        end_recipes_src = _git("show", f"{STEP14_FINAL_COMMIT}:gx-h/gx_core/p0/v6_recipes.py")
        self.assertEqual(
            _func_source(end_recipes_src, "instantiate"),
            _func_source(base_recipes_src, "instantiate"),
            "v6_recipes.instantiate must remain unchanged across Step 14",
        )

        # 4. Zero .pyc under plugins/installed
        pyc = list((HARNESS_ROOT / "plugins" / "installed").rglob("*.pyc"))
        self.assertEqual(pyc, [], f"Unexpected .pyc under plugins/installed: {pyc[:5]}")

        # 5. Four-seat real menu structural delta vs b9ec8af9: ONLY slice_steps on discovery+harness_policy seats!
        # Load baseline query_tool from b9ec8af9 in an isolated namespace to avoid hardcoding snapshots.
        old_src = _git("show", f"{STEP14_BASE_COMMIT}:gx-h/gx_core/p0/v62_native.py")
        old_ns = {"__name__": "gx_core.p0._v62_native_base", "__package__": "gx_core.p0"}
        exec(compile(old_src, "<b9ec8af9:v62_native.py>", "exec"), old_ns)
        base_query_tool = old_ns["query_tool"]

        with tempfile.TemporaryDirectory(prefix="gx_s14_menu_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SA", m1=10.0)
            f_spec = _write_meter_spec(td / "s.json", site_id="SA")
            for mode_name, extra_spec in (
                ("working_plan", {}),
                ("explicit_method_scope", {"method_scope_policy": pi_method_scope.POLICY_LEGACY}),
            ):
                ws = td / f"ws_{mode_name}"
                with ResearchStudy(
                    ws,
                    spec_updates={
                        "project": f"s14-menu-{mode_name}",
                        "research_effort": "medium",
                        "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                        "input_files": [{"path": str(f_a), "role": "raw_telemetry"}, {"path": str(f_spec), "role": "meter_spec"}],
                        **extra_spec,
                    },
                ) as s:
                    # Seat 1: Normal Run Lead
                    lead_brief = v6_native.brief(s.roots._binding(s.lead.thread))
                    self.assertTrue(lead_brief.get("catalog_discovery") or lead_brief.get("catalog_discovery_available"))
                    # Seat 2: Folded Run Lead (after opening survey)
                    s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "open-q")
                    folded_brief = {**lead_brief, "folded_opening": True}
                    # Seat 3: Module seat with gx_query_catalog (both working_plan & explicit gx.method_scope/1!)
                    mod_open = s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "ad_hoc",
                            "module_version": "1",
                            "round": 1,
                            "focus": "Inspect meter readings.",
                            "expected_delivery": "Report readings.",
                            "input_refs": [s.materials[0]],
                            "operation_key": f"mod-{mode_name}",
                            "capabilities": [METER_INGEST_CAP],
                            "method_choices": [],
                            "tools": ["gx_query_catalog", "gx_read_artifact", "gx_submit_module_report"],
                            "sub_budget": {"api_calls": 3, "tokens": 4000, "worker_tasks": 2},
                        },
                        "open-mod",
                    )
                    mod_actor = s.bind(mod_open["task_id"])
                    mod_brief = v6_native.brief(s.roots._binding(mod_actor.thread))
                    self.assertTrue(
                        mod_brief.get("catalog_discovery_available"),
                        f"Module brief missing catalog_discovery_available under {mode_name}",
                    )
                    # Seat 4: Native subagent / L2 seat (with and without discovery)
                    sub_disc_brief = {**mod_brief, "scope": "subagent:1", "allowed_tools": ["gx_query_catalog", "gx_read_artifact"]}
                    legacy_brief = {
                        "run_id": s.run_id,
                        "scope": "run",
                        "allowed_tools": ["gx_query_catalog"],
                    }

                    for seat_label, brief in (
                        ("lead", lead_brief),
                        ("folded_lead", folded_brief),
                        ("module", mod_brief),
                        ("subagent_discovery", sub_disc_brief),
                    ):
                        cur = v62_native.query_tool(brief)
                        old = base_query_tool(brief)
                        self.assertIn("slice_steps", cur["inputSchema"]["properties"], f"{mode_name}/{seat_label}")
                        self.assertNotIn("slice_steps", old["inputSchema"]["properties"])
                        cur_stripped = deepcopy(cur)
                        cur_stripped["inputSchema"]["properties"].pop("slice_steps")
                        self.assertEqual(
                            _strip_descriptions(cur_stripped),
                            _strip_descriptions(old),
                            f"Unexpected structural menu delta for {mode_name}/{seat_label}",
                        )

                    # Legacy seat MUST NOT expose slice_steps
                    cur_leg = v62_native.query_tool(legacy_brief)
                    old_leg = base_query_tool(legacy_brief)
                    self.assertNotIn("slice_steps", cur_leg["inputSchema"]["properties"])
                    self.assertEqual(_strip_descriptions(cur_leg), _strip_descriptions(old_leg))

    def test_02_public_recipe_projection_pre_search_sanitization_4tuple_and_interface_diff(self):
        """Pre-search sanitization on BOTH catalog exits, macro/children preservation, real 4-tuple
        alignment (yeast 3 versions + dual-provider TL1A), and 3-pair interface-diff checks."""
        defn = _make_synthetic_recipe_definition()
        dig = ids.sha256_of_obj(defn)
        card_raw = v6_recipes._card("meter-audit-syn@1", dig, defn)
        card_raw["source_run_id"] = "PRIVATE_RUN_TOKEN_991"
        card_raw["macro"] = defn["macro"]
        card_raw["decision_point"] = defn["decision_point"]
        card_raw["children"] = defn["children"]
        vis_keys = {("meter-audit-syn@1", dig), ("visible-child@1", "d" * 64)}

        # 1. Internal material fit STILL distinguishes source_schema on raw card
        mat_match = [{"artifact_ref": "gxa_1", "kind": "run_input", "media_type": "application/json", "source_schema": "PRIVATE_SCHEMA_PROBE_771"}]
        mat_other = [{"artifact_ref": "gxa_2", "kind": "run_input", "media_type": "application/json", "source_schema": "DIFFERENT_SCHEMA_999"}]
        fit_raw = capability_summary.evaluate_material_fit({"inputs": {"raw_a": card_raw["inputs"]["raw_a"]}}, mat_match)
        fit_mis = capability_summary.evaluate_material_fit({"inputs": {"raw_a": card_raw["inputs"]["raw_a"]}}, mat_other)
        self.assertIsNotNone(fit_raw)
        self.assertIsNotNone(fit_mis)

        # 2. Pre-search sanitization blocks EVERY private probe token on BOTH discovery & legacy exits
        pub_card = recipe_views.public_recipe_card(card_raw, visible_keys=vis_keys)
        pub_graph = recipe_views.project_recipe_graph(defn, dig, reference="meter-audit-syn@1", visible_keys=vis_keys)
        probe_tokens = (
            "PRIVATE_RUN_TOKEN_991",
            "PRIVATE_SCHEMA_PROBE_771",
            "PRIVATE_SCHEMA_SPEC_772",
            "PRIVATE_PARAM_PROBE_773",
            "PRIVATE_STEP_QUESTION_774",
            "PRIVATE_GATE_POINTER_775",
            "PRIVATE_STEP_A_QUESTION_776",
            "PRIVATE_DECISION_QUESTION_777",
            "PRIVATE_MACRO_MOD_QUESTION_778",
            "PRIVATE_MACRO_DELIVERY_779",
            "PRIVATE_BUDGET_780",
            "PRIVATE_COMM_781",
            "PRIVATE_MACRO_JOIN_QUESTION_782",
            "PRIVATE_HIDDEN_CHILD_783",
        )
        blob_card = ids.canonical_json(pub_card)
        blob_graph = ids.canonical_json(pub_graph)
        for tok in probe_tokens:
            self.assertNotIn(tok, blob_card, f"Leaked {tok} in public_recipe_card")
            self.assertNotIn(tok, blob_graph, f"Leaked {tok} in project_recipe_graph")
            # Discovery search matcher (_fields / _match) MUST NOT hit sanitized row
            self.assertFalse(
                catalog_index._match(catalog_index._fields(pub_card), catalog_index._words(tok)),
                f"Discovery _match hit hidden probe token {tok}",
            )
            # Legacy search exit (catalog_resources.query) MUST return total == 0 for every probe token
            with patch.object(catalog_resources, "rows_for_kind", return_value=[pub_card]):
                leg_res = catalog_resources.query(None, "r1", {"scope": "run"}, "recipe", {"query": tok}, [], [])
                self.assertEqual(leg_res["total"], 0, f"Legacy exit leaked {tok}")
        self.assertNotIn("has_nondefault_parameters", blob_card)
        self.assertNotIn("has_nondefault_parameters", blob_graph)

        # 3. Structural preservation: macro join ports.slot, alternatives discriminator + output_name, inspect, children
        m_pub = pub_graph["governance_obligations"]["macro"]
        self.assertEqual(m_pub["join"]["ports"][0]["slot"], "clock")
        self.assertEqual(m_pub["join"]["ports"][0]["alternatives"], [{"module": "mod_a", "output_name": "report"}])
        self.assertEqual(m_pub["decision"]["inspect"], ["clock"])
        self.assertEqual([c["recipe"] for c in pub_graph["governance_obligations"]["children"]], ["visible-child@1"])
        self.assertEqual(pub_graph["governance_obligations"]["hidden_children_count"], 1)
        self.assertEqual(
            pub_graph["steps"][1]["evidence_gate"],
            {
                "producer_step": "A",
                "source_input": "raw_a",
                "source_role": "raw_telemetry",
                "output_name": "telemetry_series.json",
                "require_lead_review": True,
                "criteria_redacted": True,
            },
        )

        # 4. Real 4-tuple method contract alignment (yeast 3 versions + dual-provider TL1A)
        idx = json.loads((HARNESS_ROOT / "config" / "static_catalog_index.json").read_text(encoding="utf-8"))
        active_method_rows = [
            {
                "kind": "method",
                "reference": m["capability_version"],
                "digest": m["portable_sha256"],
                "provider": m.get("provider"),
                "provider_sha256": m.get("provider_sha256"),
                "_spec": m,
            }
            for m in idx["active_methods"]
        ]
        # 4a. Archived yeast-enzyme-evidence@1.0.1 is NOT in active_methods -> MUST report unavailable_or_invisible (never guess 1.1.0!)
        y101 = next(m for m in idx["archived_extra_methods"] if m["capability_version"] == "yeast-enzyme-mcp@2")
        y110 = next(m for m in idx["active_methods"] if m["capability_version"] == "yeast-enzyme-mcp@3")
        yeast_def = {
            "steps": [
                {"slot": "old_y", "capability": y101["capability_version"], "method_digest": y101["portable_sha256"]},
                {"slot": "cur_y", "capability": y110["capability_version"], "method_digest": y110["portable_sha256"]},
            ],
            "provider_pins": {
                y101["capability_version"]: {"plugin": {"id": "org.gx.yeast-enzyme-evidence", "version": "1.0.1", "sha256": y101["provider_sha256"]}},
                y110["capability_version"]: {"plugin": {"id": "org.gx.yeast-enzyme-evidence", "version": "1.1.0", "sha256": y110["provider_sha256"]}},
            },
        }
        ymc = {c["capability"]: c for c in recipe_views._align_method_contracts(yeast_def, active_method_rows)}
        self.assertEqual(ymc["yeast-enzyme-mcp@2"]["status"], "unavailable_or_invisible")
        self.assertEqual(ymc["yeast-enzyme-mcp@2"]["provider"], "org.gx.yeast-enzyme-evidence@1.0.1")
        self.assertEqual(ymc["yeast-enzyme-mcp@2"]["provider_sha256"], y101["provider_sha256"])
        self.assertEqual(ymc["yeast-enzyme-mcp@3"]["status"], "no_declared_parameters")
        self.assertIsNone(ymc["yeast-enzyme-mcp@3"]["parameter_specs"])

        # 4b. Dual-provider TL1A pair (same cap + portable_sha256, different provider + provider_sha256)
        tl1a_all = [
            {
                "kind": "method",
                "reference": m["capability_version"],
                "digest": m["portable_sha256"],
                "provider": m.get("provider"),
                "provider_sha256": m.get("provider_sha256"),
                "_spec": {**m, "parameter_specs": {"cutoff": {"type": "float", "default": 1.5}}},
            }
            for m in (idx["active_methods"] + idx["archived_extra_methods"])
            if m["capability_version"] == "tl1a-coordinate-quality@1"
        ]
        self.assertEqual(len(tl1a_all), 2)
        p0_id, p0_ver = tl1a_all[0]["provider"].split("@", 1)
        tl1a_exact = {
            "steps": [{"slot": "q", "capability": tl1a_all[0]["reference"], "method_digest": tl1a_all[0]["digest"]}],
            "provider_pins": {tl1a_all[0]["reference"]: {"plugin": {"id": p0_id, "version": p0_ver, "sha256": tl1a_all[0]["provider_sha256"]}}},
        }
        res_exact = recipe_views._align_method_contracts(tl1a_exact, tl1a_all)
        self.assertEqual(res_exact[0]["status"], "declared")
        self.assertEqual(res_exact[0]["provider"], tl1a_all[0]["provider"])
        self.assertEqual(res_exact[0]["parameter_specs"]["cutoff"]["default"], 1.5)
        tl1a_ambig = {
            "steps": [{"slot": "q", "capability": tl1a_all[0]["reference"], "method_digest": tl1a_all[0]["digest"]}],
            "provider_pins": {},
        }
        res_ambig = recipe_views._align_method_contracts(tl1a_ambig, tl1a_all)
        self.assertEqual(res_ambig[0]["status"], "ambiguous_provider")
        self.assertIsNone(res_ambig[0]["parameter_specs"])

        # 4c. Codex R01 #3: single-card mismatch (explicit None builtin vs unrecorded {} vs incomplete pin)
        #     & dual-digest pinned_deployment_missing (installed B=0.25 vs run-bound A=0.75)
        single_plugin_row = {
            "kind": "method", "reference": "meter@1", "digest": "a" * 64,
            "provider": "org.demo.meter@1.0.0", "provider_sha256": "1" * 64, "_spec_provider_digest": "1" * 64,
            "_spec": {"parameter_specs": {"alpha": {"type": "float", "default": 0.25}}},
        }
        step_m = [{"slot": "s", "capability": "meter@1", "method_digest": "a" * 64}]
        # Exact 4-tuple -> declared
        mc_ok = recipe_views._align_method_contracts(
            {"steps": step_m, "provider_pins": {"meter@1": {"plugin": {"id": "org.demo.meter", "version": "1.0.0", "sha256": "1" * 64}}}},
            [single_plugin_row],
        )[0]
        self.assertEqual(mc_ok["status"], "declared")
        self.assertEqual(mc_ok["parameter_specs"]["alpha"]["default"], 0.25)
        # Explicit builtin None MUST NOT borrow plugin card!
        mc_none = recipe_views._align_method_contracts({"steps": step_m, "provider_pins": {"meter@1": None}}, [single_plugin_row])[0]
        self.assertEqual(mc_none["status"], "unavailable_or_invisible")
        self.assertIsNone(mc_none["parameter_specs"])
        # Unrecorded provider_pins={} MUST NOT borrow single plugin card!
        mc_unrec = recipe_views._align_method_contracts({"steps": step_m, "provider_pins": {}}, [single_plugin_row])[0]
        self.assertEqual(mc_unrec["status"], "unavailable_or_invisible")
        self.assertIsNone(mc_unrec["parameter_specs"])
        # Incomplete plugin pin (missing sha256) preserves provider name but MUST stay unknown!
        mc_inc = recipe_views._align_method_contracts(
            {"steps": step_m, "provider_pins": {"meter@1": {"plugin": {"id": "org.demo.meter", "version": "1.0.0"}}}},
            [single_plugin_row],
        )[0]
        self.assertEqual(mc_inc["provider"], "org.demo.meter@1.0.0")
        self.assertIsNone(mc_inc["provider_sha256"])
        self.assertEqual(mc_inc["status"], "unavailable_or_invisible")
        self.assertIsNone(mc_inc["parameter_specs"])
        # Explicit builtin None DOES match a genuine builtin card (provider=None, sha=None)
        builtin_row = {
            "kind": "method", "reference": "meter@1", "digest": "a" * 64,
            "provider": None, "provider_sha256": None, "_spec_provider_digest": None,
            "_spec": {"parameter_specs": {"alpha": {"type": "float", "default": 0.5}}},
        }
        mc_bi = recipe_views._align_method_contracts({"steps": step_m, "provider_pins": {"meter@1": None}}, [single_plugin_row, builtin_row])[0]
        self.assertEqual(mc_bi["status"], "declared")
        self.assertEqual(mc_bi["parameter_specs"]["alpha"]["default"], 0.5)
        # Dual-digest pinned_deployment_missing row (installed B vs run-bound _spec A=0.75):
        # querying A returns 0.75; querying B MUST NOT borrow A's 0.75!
        dual_digest_row = {
            "kind": "method", "reference": "meter@1", "digest": "a" * 64,
            "provider": "org.demo.meter@1.0.0", "provider_sha256": "b" * 64,
            "_bound_provider_digest": "a" * 64, "_spec_provider_digest": "a" * 64,
            "_spec": {"parameter_specs": {"alpha": {"type": "float", "default": 0.75}}},
        }
        mc_a = recipe_views._align_method_contracts(
            {"steps": step_m, "provider_pins": {"meter@1": {"plugin": {"id": "org.demo.meter", "version": "1.0.0", "sha256": "a" * 64}}}},
            [dual_digest_row],
        )[0]
        self.assertEqual(mc_a["status"], "declared")
        self.assertEqual(mc_a["parameter_specs"]["alpha"]["default"], 0.75)
        mc_b = recipe_views._align_method_contracts(
            {"steps": step_m, "provider_pins": {"meter@1": {"plugin": {"id": "org.demo.meter", "version": "1.0.0", "sha256": "b" * 64}}}},
            [dual_digest_row],
        )[0]
        self.assertEqual(mc_b["status"], "unavailable_or_invisible")
        self.assertIsNone(mc_b["parameter_specs"])

        # 4d. Claude R01 F3: pin capability_summary._build_compact_card recipe branch whitelist keys!
        for lmode, rmode, exp_keys in (
            ("legacy", "legacy", {"ref", "title", "entry"}),
            ("a3", "a2", {"kind", "ref", "title", "entry", "mat"}),
        ):
            compact_rec = capability_summary._build_compact_card(
                {"row": {**card_raw, "kind": "recipe", "status": "available"}, "material_fit": {"state": "matched"}},
                scope="run", bound_tools=frozenset({"gx_instantiate_recipe"}),
                can_instantiate_recipe=True, current=True, scope_info=None,
                dep_state_by_key={}, layout_mode=lmode, ranking_mode=rmode,
            )
            self.assertEqual(set(compact_rec.keys()), exp_keys)
            self.assertNotIn("PRIVATE_SCHEMA_PROBE_771", ids.canonical_json(compact_rec))

        # 5. public_interface_identical_definitions_differ — 3 contrast pairs!
        base_d = _make_synthetic_recipe_definition(include_hidden_child=False)
        base_dig = ids.sha256_of_obj(base_d)
        # (a) Changed title + hidden gate equals + hidden params -> True
        diff_hidden = _make_synthetic_recipe_definition(
            title="Renamed Meter Audit", gate_equals=False, step_params={"secret_param": "OTHER"}, include_hidden_child=False
        )
        diff_hidden_dig = ids.sha256_of_obj(diff_hidden)
        self.assertNotEqual(base_dig, diff_hidden_dig)
        defs_a = {("r1@1", base_dig): base_d, ("r2@1", diff_hidden_dig): diff_hidden}
        g_a = recipe_views.attach_interface_differ_flag(
            recipe_views.project_recipe_graph(base_d, base_dig, reference="r1@1", visible_keys=set(defs_a)),
            defs_a, base_rows=(), visible_keys=set(defs_a),
        )
        self.assertTrue(g_a["public_interface_identical_definitions_differ"])

        # (b) Swapped consumption role order -> False
        diff_order = _make_synthetic_recipe_definition(
            role_order=["meter_spec", "telemetry_series"], include_hidden_child=False
        )
        diff_order_dig = ids.sha256_of_obj(diff_order)
        defs_b = {("r1@1", base_dig): base_d, ("r_ord@1", diff_order_dig): diff_order}
        g_b = recipe_views.attach_interface_differ_flag(
            recipe_views.project_recipe_graph(base_d, base_dig, reference="r1@1", visible_keys=set(defs_b)),
            defs_b, base_rows=(), visible_keys=set(defs_b),
        )
        self.assertFalse(g_b["public_interface_identical_definitions_differ"])

        # (c) Changed join port mapping (slot / module-vs-step discriminator / output_name) -> False
        for variant_kw in (
            {"join_port_slot": "other_slot"},
            {"join_alt_kind": "step", "join_alt_target": "A"},
            {"join_alt_out": "other_report"},
        ):
            diff_join = _make_synthetic_recipe_definition(include_hidden_child=False, **variant_kw)
            dj_dig = ids.sha256_of_obj(diff_join)
            defs_c = {("r1@1", base_dig): base_d, ("r_j@1", dj_dig): diff_join}
            g_c = recipe_views.attach_interface_differ_flag(
                recipe_views.project_recipe_graph(base_d, base_dig, reference="r1@1", visible_keys=set(defs_c)),
                defs_c, base_rows=(), visible_keys=set(defs_c),
            )
            self.assertFalse(g_c["public_interface_identical_definitions_differ"], f"Failed contrast for {variant_kw}")

    def test_03_slice_steps_read_only_write_guard_and_meter_branch_e2e(self):
        """Write-callback zero-call guard (Codex R02 {'slice_steps':['E']} counterexample), server
        validation, L2/named/positional/governance templates, and real Meter-Audit Branch E2E."""
        # 1. Pure unit checks on slice_recipe edge cases: non-topo order, repeated consumer dedup,
        #    authorized_lookup, calibration/evaluation/L2/declared-vs-no-declared params, named vs positional.
        decl_method = {
            "kind": "method",
            "reference": "m-clean@1",
            "digest": "1" * 64,
            "provider": "org.example@1.0.0",
            "provider_sha256": "2" * 64,
            "_spec": {"parameter_specs": {"alpha": {"type": "float", "default": 0.25}}},
        }
        edge_def = {
            "schema": "gx.research-recipe/4",
            "inputs": {"ext_x": {"kind": "run_input", "media_type": "application/json", "consumers": [{"step": "S2", "input_index": 0}]}},
            "provider_pins": {"m-clean@1": {"plugin": {"id": "org.example", "version": "1.0.0", "sha256": "2" * 64}}},
            "steps": [
                # Intentionally reverse-topological order!
                {
                    "slot": "S2",
                    "capability": "m-clean@1",
                    "method_digest": "1" * 64,
                    "inputs": [
                        {"step": "S0", "output": "out.json"},
                        {"step": "S0", "output": "out.json"},
                        {"authorized_lookup": "ref_db"},
                    ],
                    "input_role_order": ["primary", "secondary", "ref_db"],
                    "input_edge_origins": ["explicit", "sibling_job_output", "authorized_lookup"],
                    "outputs": [{"name": "final.json", "kind": "file:json", "nature": "analysis"}],
                    "depends_on": ["S1"],
                },
                {
                    "slot": "S1",
                    "capability": "m-clean@1",
                    "method_digest": "1" * 64,
                    "inputs": [{"step": "S0", "output": "out.json"}],
                    "input_role_order": ["in_a"],
                    "outputs": [{"name": "mid.json", "kind": "file:json", "nature": "analysis"}],
                    "depends_on": [],
                },
                {
                    "slot": "S0",
                    "capability": "m-clean@1",
                    "method_digest": "1" * 64,
                    "inputs": [{"input": "ext_x"}],
                    "input_role_order": ["raw"],
                    "outputs": [{"name": "out.json", "kind": "file:json", "nature": "observed"}],
                    "depends_on": [],
                },
            ],
            "calibration": {"step": "S1", "scope": "private"},
            "evaluation": {"step": "S2", "holdout_input": "ext_x"},
        }
        sl_s2 = recipe_views.slice_recipe(
            edge_def, "f" * 64, ["S2"], reference="edge-rec@1", base_rows=[decl_method], named_inputs=True, can_decide=True,
        )
        # Repeated (S0, out.json) deduplicated to ONE promoted slot with 2 consumer entries!
        self.assertEqual(len(sl_s2["promoted_external_inputs"]), 1)
        pinfo = next(iter(sl_s2["promoted_external_inputs"].values()))
        self.assertEqual([(c["step"], c["input_index"], c["role"]) for c in pinfo["consumers"]], [("S2", 0, "primary"), ("S2", 1, "secondary")])
        # authorized_lookup preserved
        self.assertEqual(sl_s2["selected_steps"][0]["wiring"][2], {"kind": "authorized_lookup", "role": "ref_db", "origin": "authorized_lookup"})
        # S2 is evaluation holdout step -> submittable=False, evaluation_holdout in required_to_fill
        self.assertFalse(sl_s2["add_node_templates"][0]["submittable"])
        self.assertIn("evaluation_holdout", sl_s2["add_node_templates"][0]["required_to_fill"])
        # Clean step (S0) -> submittable=True on Lead (both named & positional), False with suggestion on L2!
        sl_named = recipe_views.slice_recipe(edge_def, "f" * 64, ["S0"], reference="edge-rec@1", base_rows=[decl_method], named_inputs=True, can_decide=True)
        self.assertTrue(sl_named["add_node_templates"][0]["submittable"])
        self.assertEqual(sl_named["add_node_templates"][0]["menu_format"], "named")
        self.assertEqual(sl_named["add_node_templates"][0]["add_node_draft"]["parameters"], {"alpha": 0.25})
        self.assertNotIn("derived_from_recipe", sl_named["add_node_templates"][0]["add_node_draft"])
        sl_pos = recipe_views.slice_recipe(edge_def, "f" * 64, ["S0"], reference="edge-rec@1", base_rows=[decl_method], named_inputs=False, can_decide=True)
        self.assertEqual(sl_pos["add_node_templates"][0]["menu_format"], "positional")
        self.assertIsInstance(sl_pos["add_node_templates"][0]["add_node_draft"]["inputs"], list)
        self.assertIsInstance(sl_pos["add_node_templates"][0]["add_node_draft"]["inputs"][0], str)
        sl_l2 = recipe_views.slice_recipe(edge_def, "f" * 64, ["S0"], reference="edge-rec@1", base_rows=[decl_method], named_inputs=True, can_decide=False)
        self.assertFalse(sl_l2["add_node_templates"][0]["submittable"])
        self.assertEqual(sl_l2["add_node_templates"][0]["suggestion"], "suggest_to_lead_for_gx_decide_revision")
        self.assertNotIn("add_node_draft", sl_l2["add_node_templates"][0])
        # Pure macro recipe unknown slot -> empty available_compute_slots
        with self.assertRaises(SchemaInvalid) as ctx_macro:
            recipe_views.slice_recipe({"steps": [], "macro": {"modules": [], "join": {"ports": []}}}, "0" * 64, ["X"], reference="macro-only@1")
        self.assertEqual(ctx_macro.exception.details["available_compute_slots"], [])

        # 1b. Codex R01 #1: Two-step slice (reverse-stored wait -> read) directly consumed through
        #     v624_operations._resolve_draft_subject_names & v6_graph._aliases under BOTH named & positional!
        from gx_core.capabilities import contract as capability_contract
        from gx_core.p0 import v6_graph, v624_operations
        two_step_def = {
            "schema": "gx.research-recipe/4",
            "inputs": {"x": {"kind": "run_input", "media_type": "application/json", "consumers": [{"step": "wait", "input_index": 0, "role": "raw"}]}},
            "provider_pins": {"m-clean@1": {"plugin": {"id": "org.example", "version": "1.0.0", "sha256": "2" * 64}}},
            "steps": [
                {
                    "slot": "read", "capability": "m-clean@1", "method_digest": "1" * 64,
                    "inputs": [{"step": "wait", "output": "out"}], "input_role_order": ["upstream"],
                    "outputs": [{"name": "summary.json", "kind": "file:json", "nature": "analysis"}],
                    "depends_on": ["wait"],
                },
                {
                    "slot": "wait", "capability": "m-clean@1", "method_digest": "1" * 64,
                    "inputs": [{"input": "x"}], "input_role_order": ["raw"],
                    "outputs": [{"name": "out", "kind": "file:json", "nature": "observed"}],
                    "depends_on": [],
                },
            ],
        }
        for is_named in (True, False):
            sl2 = recipe_views.slice_recipe(two_step_def, "f" * 64, ["wait", "read"], reference="two-step@1", base_rows=[decl_method], named_inputs=is_named, can_decide=True)
            self.assertEqual([t["slot"] for t in sl2["add_node_templates"]], ["wait", "read"])
            self.assertTrue(all(t["submittable"] for t in sl2["add_node_templates"]))
            # Fill ONLY listed external placeholders (<branch>, <scientific question>, <x>) — NEVER touch local:wait!
            ops = [_make_branch("b_two")]
            for t in sl2["add_node_templates"]:
                op = deepcopy(t["add_node_draft"])
                op["branch"] = "local:b_two"
                op["question"] = f"Run {t['slot']}."
                if is_named:
                    for item in op["inputs"]:
                        if item["ref"] == "<x>":
                            item["ref"] = "gxa_real_x"
                else:
                    op["inputs"] = ["gxa_real_x" if r == "<x>" else r for r in op["inputs"]]
                ops.append(op)
            v624_operations._resolve_draft_subject_names(None, "demo", ops, {}, {})
            alias_map = v6_graph._aliases(ops, "demo")
            wait_id = alias_map["local:wait"]
            read_op = ops[2]
            self.assertEqual(read_op["depends_on"], ["local:wait"])
            self.assertEqual(alias_map[read_op["depends_on"][0]], wait_id)
            if is_named:
                self.assertEqual(read_op["inputs"], [{"role": "upstream", "ref": "local:wait", "output": "out"}])
                self.assertEqual(alias_map[read_op["inputs"][0]["ref"]], wait_id)
            else:
                self.assertEqual(read_op["inputs"], ["local:wait"])
                self.assertEqual(alias_map[read_op["inputs"][0]], wait_id)
                self.assertEqual(read_op["input_ports"], [{"index": 0, "output": "out"}])
            self.assertNotIn("<local:wait>", ids.canonical_json(read_op))
            self.assertTrue(wait_id.startswith("node_"))

        # 1c. Codex R01 #2: default_from:raw derived input stays derived via resolve_named_inputs,
        #     explicit duplicate deduplicates required_to_fill, positional non-explicit guards submittable=False,
        #     and cross-boundary pure_wait surfaces in template required_to_fill & unresolved_depends_on!
        derived_def = {
            "schema": "gx.research-recipe/4",
            "inputs": {"x": {"kind": "run_input", "media_type": "application/json", "consumers": [{"step": "df", "input_index": 0, "role": "raw"}]}},
            "provider_pins": {"m-clean@1": {"plugin": {"id": "org.example", "version": "1.0.0", "sha256": "2" * 64}}},
            "steps": [
                {
                    "slot": "df", "capability": "m-clean@1", "method_digest": "1" * 64,
                    "inputs": [{"input": "x"}, {"input": "x"}],
                    "input_role_order": ["raw", "baseline"],
                    "input_edge_origins": ["explicit", "default_from:raw"],
                    "outputs": [{"name": "out.json", "kind": "file:json", "nature": "analysis"}],
                    "depends_on": ["wait_only"],
                },
                {
                    "slot": "dup_exp", "capability": "m-clean@1", "method_digest": "1" * 64,
                    "inputs": [{"input": "x"}, {"input": "x"}],
                    "input_role_order": ["a", "b"],
                    "input_edge_origins": ["explicit", "explicit"],
                    "outputs": [{"name": "d.json", "kind": "file:json", "nature": "analysis"}],
                    "depends_on": [],
                },
                {
                    "slot": "wait_only", "capability": "m-clean@1", "method_digest": "1" * 64,
                    "inputs": [{"input": "x"}], "input_role_order": ["raw"],
                    "outputs": [{"name": "w.json", "kind": "file:json", "nature": "observed"}],
                    "depends_on": [],
                },
            ],
        }
        sl_df = recipe_views.slice_recipe(derived_def, "f" * 64, ["df"], reference="df-rec@1", base_rows=[decl_method], named_inputs=True, can_decide=True)
        tpl_df = sl_df["add_node_templates"][0]
        self.assertTrue(tpl_df["submittable"])
        self.assertEqual(tpl_df["required_to_fill"], ["branch", "question", "input:x", "depends_on:wait_only"])
        self.assertEqual(tpl_df["unresolved_depends_on"], ["wait_only"])
        self.assertEqual(tpl_df["add_node_draft"]["inputs"], [{"role": "raw", "ref": "<x>"}])
        # Verify REAL resolve_named_inputs restores [explicit, default_from:raw] losslessly!
        df_contract = capability_contract.MethodContract(
            capability_version="m-clean@1",
            portable_sha256="1" * 64,
            provider="org.example@1.0.0",
            provider_sha256="2" * 64,
            fixed_slots=(
                capability_contract.InputSlot(role="raw", order=0, required=True, argv_optional=False),
                capability_contract.InputSlot(role="baseline", order=1, required=False, argv_optional=False, default_from="raw"),
            ),
            grouped_inputs=None,
            parameters=(),
            outputs=(),
        )
        filled_df_inputs = [{**it, "ref": "gxa_meter_1"} for it in tpl_df["add_node_draft"]["inputs"]]
        resolved_df = capability_contract.resolve_named_inputs(df_contract, filled_df_inputs)
        self.assertEqual([(e.role, e.ref, e.origin) for e in resolved_df], [("raw", "gxa_meter_1", "explicit"), ("baseline", "gxa_meter_1", "default_from:raw")])
        # Positional mode cannot losslessly express default_from -> submittable=False
        sl_df_pos = recipe_views.slice_recipe(derived_def, "f" * 64, ["df"], reference="df-rec@1", base_rows=[decl_method], named_inputs=False, can_decide=True)
        self.assertFalse(sl_df_pos["add_node_templates"][0]["submittable"])
        self.assertIn("derived_input_origins", sl_df_pos["add_node_templates"][0]["required_to_fill"])
        # Explicit duplicate keeps BOTH inputs in order while deduplicating required_to_fill!
        sl_dup = recipe_views.slice_recipe(derived_def, "f" * 64, ["dup_exp"], reference="df-rec@1", base_rows=[decl_method], named_inputs=True, can_decide=True)
        self.assertEqual(sl_dup["add_node_templates"][0]["required_to_fill"], ["branch", "question", "input:x"])
        self.assertEqual(sl_dup["add_node_templates"][0]["add_node_draft"]["inputs"], [{"role": "a", "ref": "<x>"}, {"role": "b", "ref": "<x>"}])

        # 2. REAL Meter-Audit Branch E2E + Write-Callback Zero-Call Guard!
        with tempfile.TemporaryDirectory(prefix="gx_s14_meter_") as tmp:
            td = Path(tmp)
            ws = td / "ws_meter"
            f_a = _write_telemetry(td / "site_a.json", site_id="SA", m1=10.0)
            f_t = _write_telemetry(td / "site_t.json", site_id="ST", m1=14.0)
            f_spec_b = _write_meter_spec(td / "spec_b.json", site_id="SA", tolerance_kwh=0.05)
            f_spec_f = _write_meter_spec(td / "spec_f.json", site_id="SA", tolerance_kwh=0.08)
            f_new = _write_telemetry(td / "site_new.json", site_id="SNEW", m1=22.0)
            f_spec_new = _write_meter_spec(td / "spec_new.json", site_id="SNEW", tolerance_kwh=0.05)

            ws_budget = {
                "job_submissions": 60, "worker_tasks": 120, "cpu_seconds": 3600,
                "api_calls": 120, "tokens": 300000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
            }
            with ResearchStudy(
                ws,
                spec_updates={
                    "project": "step14-meter-branch",
                    "research_effort": "medium",
                    "workspace_budget": ws_budget,
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [
                        {"path": str(f_a), "role": "raw_a"},
                        {"path": str(f_t), "role": "raw_t"},
                        {"path": str(f_spec_b), "role": "spec_b"},
                        {"path": str(f_spec_f), "role": "spec_f"},
                    ],
                },
            ) as s1:
                raw_a, raw_t, spec_b, spec_f = s1.materials[:4]
                # Codex R02 strongest counterexample: {"slice_steps": ["E"]} BEFORE opening overview
                # with pending pi_quantities / working_plan -> 0 write callback invocations!
                with (
                    patch.object(pi_quantities, "record", wraps=pi_quantities.record) as m_piq,
                    patch.object(pi_method_scope, "record", wraps=pi_method_scope.record) as m_pims,
                    patch.object(pi_method_scope, "update_working_plan", wraps=pi_method_scope.update_working_plan) as m_wp,
                ):
                    with self.assertRaises(SchemaInvalid):
                        s1.call(s1.lead, v62_native.QUERY, {"slice_steps": ["E"]}, "bad-slice-no-ref")
                    with self.assertRaises(SchemaInvalid):
                        s1.call(s1.lead, v62_native.QUERY, {"slice_steps": ["E"], "reference": "   "}, "bad-slice-blank-ref")
                    with self.assertRaises(SchemaInvalid):
                        s1.call(s1.lead, v62_native.QUERY, {"slice_steps": ["E"], "reference": "x@1", "working_plan": []}, "bad-slice-wp")
                    self.assertEqual(m_piq.call_count, 0)
                    self.assertEqual(m_pims.call_count, 0)
                    self.assertEqual(m_wp.call_count, 0)

                s1.call(s1.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0-s1")
                # Build graph: A feeds B and F; independent wait-only T; B feeds E + evidence_gate on B + depends_on [T]
                d1 = s1.call(
                    s1.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Build meter audit graph A -> {B, F}, independent T, and gated E.",
                            "evidence_refs": [raw_a, raw_t, spec_b, spec_f],
                            "ops": [
                                _make_branch("b_meter", budget_jobs=10),
                                {
                                    "op": "add_node",
                                    "node": "local:A",
                                    "branch": "local:b_meter",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_a}],
                                    "parameters": {},
                                    "question": "Ingest Site SA telemetry.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:T",
                                    "branch": "local:b_meter",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_t}],
                                    "parameters": {},
                                    "question": "Ingest independent wait-only Site ST telemetry.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:B",
                                    "branch": "local:b_meter",
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:A"},
                                        {"role": "meter_spec", "ref": spec_b},
                                    ],
                                    "parameters": {},
                                    "question": "Compute primary balance B.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:F",
                                    "branch": "local:b_meter",
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:A"},
                                        {"role": "meter_spec", "ref": spec_f},
                                    ],
                                    "parameters": {},
                                    "question": "Compute independent branch F with exclusive spec_f.",
                                },
                            ],
                        }
                    },
                    "d1-abft",
                )
                for key in ("local:A", "local:T", "local:B", "local:F"):
                    self.assertEqual(s1.settle(d1["aliases"][key])["status"], "SUCCEEDED")
                lead1 = s1.next_actor("run")
                nid_a, nid_t, nid_b, nid_f = (d1["aliases"][k] for k in ("local:A", "local:T", "local:B", "local:F"))
                gver_b = int(s1.conn.execute("SELECT MAX(version) FROM v6_graph_versions WHERE run_id=?", (s1.run_id,)).fetchone()[0])
                d2 = s1.call(
                    lead1,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Add gated E consuming A + B with wait-only dependency T.",
                            "evidence_refs": [raw_a, spec_b],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:E",
                                    "branch": d1["aliases"]["local:b_meter"],
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": nid_a},
                                        {"role": "meter_spec", "ref": nid_b},
                                    ],
                                    "depends_on": [nid_t],
                                    "parameters": {},
                                    "question": "Run gated downstream audit E.",
                                    "evidence_gate": {
                                        "producer_node": nid_b,
                                        "producer_version": gver_b,
                                        "source_ref": spec_b,
                                        "source_role": "meter_spec",
                                        "output_name": "balance.json",
                                        "pointer": "/timestamps_monotonic",
                                        "equals": True,
                                        "require_lead_review": False,
                                    },
                                }
                            ],
                        }
                    },
                    "d2-e",
                )
                nid_e = d2["aliases"]["local:E"]
                self.assertEqual(s1.settle(nid_e)["status"], "SUCCEEDED")
                saved_card = v6_recipes.save(
                    s1.conn,
                    s1.run_id,
                    {
                        "recipe_id": "meter-branch-audit",
                        "version": "1",
                        "title": "Meter branch audit with gated E and sibling F",
                        "units": "kWh",
                        "id_alignment": "site_id",
                        "missing_values": "fail",
                        "nodes": [
                            {"slot": "A", "node_id": nid_a},
                            {"slot": "B", "node_id": nid_b},
                            {"slot": "F", "node_id": nid_f},
                            {"slot": "T", "node_id": nid_t},
                            {"slot": "E", "node_id": nid_e},
                        ],
                        "inputs": [
                            {"name": "raw_a", "artifact_ref": raw_a},
                            {"name": "raw_t", "artifact_ref": raw_t},
                            {"name": "spec_b", "artifact_ref": spec_b},
                            {"name": "spec_f", "artifact_ref": spec_f},
                        ],
                    },
                )
                rec_ref = saved_card["reference"]
                rec_dig = saved_card["digest"]

            # Run 2 in the SAME workspace DB with fresh telemetry + spec
            cfg2 = td / "goal_meter_run2.json"
            run2_budget = {
                "job_submissions": 20, "worker_tasks": 40, "cpu_seconds": 1200,
                "api_calls": 40, "tokens": 100000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1,
            }
            cfg2.write_text(
                json.dumps(
                    {
                        "project": "step14-meter-branch",
                        "workspace": {"objective_scope": "run"},
                        "research_effort": "medium",
                        "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                        "input_files": [
                            {"role": "raw_new", "path": str(f_new)},
                            {"role": "spec_new", "path": str(f_spec_new)},
                        ],
                        "run_budget": run2_budget,
                        "workspace_budget": ws_budget,
                        "turn_token_budget": 1000,
                    }
                ),
                encoding="utf-8",
            )
            res2 = subprocess.run(
                [
                    sys.executable, "-B", "-m", "gx_core.p0.cli", "research",
                    "--state", str(ws / "state"),
                    "--goal", "Reuse meter audit E on Site SNEW by replacing B with adapter C.",
                    "--goal-config", str(cfg2),
                    "--run-key", "meter-run2",
                    "--timeout", "0.001",
                ],
                cwd=HARNESS_ROOT,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{HARNESS_ROOT}:{REPO_ROOT}", "GX_CODEX_OFFLINE": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn(res2.returncode, {0, 75}, f"Run 2 start failed: {res2.stderr}\n{res2.stdout}")
            run2_id = json.loads(res2.stdout)["run_id"]
            with ResearchStudy(ws, reopen=True) as s2:
                from types import SimpleNamespace
                from gx_core.p0.roots import Roots
                s2.run_id = run2_id
                info2 = s2.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run2_id,)).fetchone()
                s2.materials = [f["artifact_ref"] for f in json.loads(info2[0])["files"]]
                s2.roots = Roots(s2.conn, run_id=run2_id, cwd=s2.state, token_budget=10)
                s2.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
                s2.lead = s2.next_actor("run")
                raw_new, spec_new = s2.materials[:2]
                s2.call(s2.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0-s2")
                # Detail check: recipe_graph present & gate criteria redacted; live discovery search cannot probe gate pointer!
                detail = s2.call(s2.lead, v62_native.QUERY, {"kind": "recipe", "reference": rec_ref}, "det-rec")
                self.assertIn("recipe_graph", detail)
                step_e_graph = next(st for st in detail["recipe_graph"]["steps"] if st["slot"] == "E")
                self.assertTrue(step_e_graph["evidence_gate"]["criteria_redacted"])
                self.assertNotIn("pointer", step_e_graph["evidence_gate"])
                self.assertNotIn("equals", step_e_graph["evidence_gate"])
                probe_live = s2.call(s2.lead, v62_native.QUERY, {"kind": "recipe", "query": "timestamps_monotonic"}, "probe-gate-live")
                self.assertEqual(probe_live["total"], 0)

                # Server-side validation negative checks on slice_steps
                for bad_args, key in (
                    ({"kind": "recipe", "reference": rec_ref, "slice_steps": []}, "empty"),
                    ({"kind": "recipe", "reference": rec_ref, "slice_steps": ["E", "E"]}, "dup"),
                    ({"kind": "recipe", "reference": rec_ref, "slice_steps": [" E "]}, "ws"),
                    ({"kind": "workflow", "reference": rec_ref, "slice_steps": ["E"]}, "alias"),
                    ({"kind": "recipe", "reference": rec_ref, "slice_steps": ["NO_SUCH_SLOT"]}, "unknown"),
                ):
                    with self.assertRaises(SchemaInvalid) as cm_bad:
                        s2.call(s2.lead, v62_native.QUERY, bad_args, f"bad-{key}")
                    if key == "unknown":
                        self.assertEqual(cm_bad.exception.details["available_compute_slots"], ["A", "B", "E", "F", "T"])

                # Valid read-only slice of ["E"]!
                sl = s2.call(s2.lead, v62_native.QUERY, {"kind": "recipe", "reference": rec_ref, "slice_steps": ["E"]}, "slice-e")
                # Isolated partial-slice response: NO whole-recipe fields!
                self.assertEqual(sl["kind"], "recipe_slice")
                for forbidden_whole in ("spec", "execution_granted", "entry_action", "input_coverage"):
                    self.assertNotIn(forbidden_whole, sl)
                self.assertEqual(sl["slice_basis_digest"], rec_dig)
                self.assertTrue(sl["endorsement_stripped"])
                self.assertTrue(isinstance(sl["suggested_derived_title"], str) and sl["suggested_derived_title"].strip())
                self.assertEqual(sl["provenance"], {"derived_from_recipe": rec_ref, "slice_basis_digest": rec_dig})
                # F is NOT in minimal_closed_steps!
                self.assertEqual(sl["minimal_closed_steps"], ["A", "B", "E", "T"])
                # F's exclusive input (spec_f) & T's exclusive input (raw_t) are NOT requested!
                self.assertNotIn("spec_f", sl["selected_external_inputs"])
                self.assertNotIn("raw_t", sl["selected_external_inputs"])
                # Gate source input (spec_b) IS preserved in selected_external_inputs
                self.assertIn("spec_b", sl["selected_external_inputs"])
                # Promoted inputs come strictly from data edges A and B, NEVER from pure-wait T!
                promo_ups = {(v["upstream_step"], v["upstream_output"]) for v in sl["promoted_external_inputs"].values()}
                self.assertEqual(promo_ups, {("A", "telemetry_series.json"), ("B", "balance.json")})
                # Pure-wait T appears in unresolved_obligations with pure_wait=True
                dep_ob = [o for o in sl["unresolved_obligations"] if o["kind"] == "depends_on" and o["upstream_step"] == "T"]
                self.assertEqual(len(dep_ob), 1)
                self.assertTrue(dep_ob[0]["pure_wait"])
                # Redacted evidence_gate appears in unresolved_obligations & blocks submittable
                gate_ob = [o for o in sl["unresolved_obligations"] if o["kind"] == "evidence_gate"]
                self.assertEqual(len(gate_ob), 1)
                self.assertTrue(gate_ob[0]["criteria_redacted"])
                self.assertFalse(sl["add_node_templates"][0]["submittable"])
                self.assertIn("evidence_gate", sl["add_node_templates"][0]["required_to_fill"])
                self.assertIn("parameters", sl["add_node_templates"][0]["required_to_fill"])
                self.assertNotIn("add_node_draft", sl["add_node_templates"][0])

                # Execute adapted branch via existing gx_decide_revision: run A once, swap B -> C (transform), run E!
                d_a2 = s2.call(
                    s2.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run A once on Site SNEW telemetry.",
                            "evidence_refs": [raw_new],
                            "ops": [
                                _make_branch("b_snew", budget_jobs=4),
                                {
                                    "op": "add_node",
                                    "node": "local:A_new",
                                    "branch": "local:b_snew",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_new}],
                                    "parameters": {},
                                    "question": "Ingest Site SNEW telemetry.",
                                },
                            ],
                        }
                    },
                    "d-s2-a",
                )
                nid_a2 = d_a2["aliases"]["local:A_new"]
                a2_res = s2.settle(nid_a2)
                self.assertEqual(a2_res["status"], "SUCCEEDED")
                lead2 = s2.next_actor("run")
                # Swap B -> C via gx_python_transform (grounded on A_new + spec_new)
                c_out = s2.call(
                    lead2,
                    python_transform.TOOL_NAME,
                    {
                        "inputs": [a2_res["result_ref"], spec_new],
                        "output_filename": "adapted_spec.json",
                        "description": "Adapt spec from fresh telemetry summary (replacement C for B).",
                        "code": (
                            "import json\n"
                            "s = json.load(open(INPUTS[0]['path']))\n"
                            "p = json.load(open(INPUTS[1]['path']))\n"
                            "json.dump({'site_id': s['site_id'], 'tolerance_kwh': p['tolerance_kwh']}, open(OUTPUT_PATH, 'w'))\n"
                        ),
                    },
                    "xform-c",
                )
                d_e2 = s2.call(
                    lead2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run sliced step E reusing A_new and adapted C without rerunning F or T.",
                            "evidence_refs": [a2_res["result_ref"], c_out["artifact_ref"]],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:E_new",
                                    "branch": d_a2["aliases"]["local:b_snew"],
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": a2_res["result_ref"]},
                                        {"role": "meter_spec", "ref": c_out["artifact_ref"]},
                                    ],
                                    "parameters": {},
                                    "question": "Audit Site SNEW balance via adapted branch C -> E.",
                                }
                            ],
                        }
                    },
                    "d-s2-e",
                )
                nid_e2 = d_e2["aliases"]["local:E_new"]
                self.assertEqual(s2.settle(nid_e2)["status"], "SUCCEEDED")
                # Verify A ran once, F & T never ran (only 2 formal jobs in Run 2 vs 5 in Run 1!), and no old endorsement inherited!
                r2_nodes = s2.conn.execute("SELECT node_id, spec_json FROM v6_nodes WHERE run_id=?", (s2.run_id,)).fetchall()
                self.assertEqual(len(r2_nodes), 2)
                e2_spec = json.loads(next(r["spec_json"] for r in r2_nodes if r["node_id"] == nid_e2))
                self.assertNotIn("recipe_decision", e2_spec)

    def test_04_project_drafts_cli_and_transform_runtime_origin_unproven_e2e(self):
        """Draft CLI (list >4, atomic export --out + grant_entry draft_sha256, revoke --draft-file
        single-target + global renamed-copy) & pre-tx transform_runtime + numpy/Bio ORIGIN_UNPROVEN."""
        with tempfile.TemporaryDirectory(prefix="gx_s14_draft_rt_") as tmp:
            td = Path(tmp)
            ws = td / "ws_dr"
            f_a = _write_telemetry(td / "site_a.json", site_id="SA", m1=10.0)
            f_spec = _write_meter_spec(td / "spec_a.json", site_id="SA")
            ws_budget = {
                "job_submissions": 30, "worker_tasks": 60, "cpu_seconds": 1800,
                "api_calls": 80, "tokens": 200000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
            }
            with ResearchStudy(
                ws,
                spec_updates={
                    "project": "step14-draft-rt",
                    "research_effort": "medium",
                    "workspace_budget": ws_budget,
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [{"path": str(f_a), "role": "raw_a"}, {"path": str(f_spec), "role": "spec_a"}],
                },
            ) as s:
                raw_a, spec_a = s.materials[:2]
                # 1. Pre-tx transform_runtime cache warm + live GX_DISABLE_DOMAIN_PACKS toggle!
                python_transform._PROBED_PACKAGES_CACHE = None
                python_transform._RUNTIME_ENV_IDENTITY_CACHE = None
                in_tx_observations: list[bool] = []
                orig_warm = python_transform.warm_runtime_hint_cache

                def _spy_warm():
                    in_tx_observations.append(bool(s.conn.in_transaction))
                    return orig_warm()

                with patch.object(python_transform, "warm_runtime_hint_cache", side_effect=_spy_warm):
                    ctx0 = s.call(s.lead, "gx_task_context", {}, "ctx-lead-0")
                self.assertTrue(in_tx_observations and all(v is False for v in in_tx_observations),
                                f"warm_runtime_hint_cache ran inside SQLite tx: {in_tx_observations}")
                rt = ctx0.get("transform_runtime")
                self.assertIsNotNone(rt)
                self.assertEqual(rt["domain_libs"], ["gx_bio_entity", "gx_meter_entity", "gx_struct_math", "scientific_units"])
                self.assertNotIn("gx_plugin_build", rt["domain_libs"])
                self.assertTrue(all("/" not in d for d in rt["domain_libs"]))
                self.assertEqual(rt["probed_packages"].get("numpy"), "1.26.4")
                self.assertEqual(rt["probed_packages"].get("Bio"), "1.88")
                self.assertIs(rt["probed_subset_only"], True)

                # Topic-paged gx_task_context MUST NOT carry transform_runtime
                ctx_paged = s.call(s.lead, "gx_task_context", {"refresh_topics": True}, "ctx-paged")
                self.assertNotIn("transform_runtime", ctx_paged)

                # Failure in runtime_hint omits hint silently without blocking execution
                with patch.object(python_transform, "runtime_hint", return_value=None):
                    ctx_err = s.call(s.lead, "gx_task_context", {}, "ctx-err")
                self.assertNotIn("transform_runtime", ctx_err)

                # Live GX_DISABLE_DOMAIN_PACKS toggle (3 -> 0 -> 3)
                old_env = os.environ.get("GX_DISABLE_DOMAIN_PACKS")
                try:
                    os.environ["GX_DISABLE_DOMAIN_PACKS"] = "1"
                    ctx_dis = s.call(s.lead, "gx_task_context", {}, "ctx-dis")
                    self.assertEqual(ctx_dis["transform_runtime"]["domain_libs"], [])
                    os.environ.pop("GX_DISABLE_DOMAIN_PACKS", None)
                    ctx_ren = s.call(s.lead, "gx_task_context", {}, "ctx-ren")
                    self.assertEqual(ctx_ren["transform_runtime"]["domain_libs"], ["gx_bio_entity", "gx_meter_entity", "gx_struct_math", "scientific_units"])
                finally:
                    if old_env is None:
                        os.environ.pop("GX_DISABLE_DOMAIN_PACKS", None)
                    else:
                        os.environ["GX_DISABLE_DOMAIN_PACKS"] = old_env

                # Lead WITHOUT gx_python_transform bound MUST NOT receive transform_runtime
                orig_tools_for = s.roots._tools_for
                with patch.object(
                    s.roots,
                    "_tools_for",
                    side_effect=lambda b: [t for t in orig_tools_for(b) if t["name"] != python_transform.TOOL_NAME],
                ):
                    ctx_no_xform = s.call(s.lead, "gx_task_context", {}, "ctx-no-xform")
                self.assertNotIn("transform_runtime", ctx_no_xform)

                # Module seat WITH gx_python_transform receives transform_runtime (Phase 20A R03 contract);
                # read-only module seat WITHOUT gx_python_transform MUST NOT receive transform_runtime.
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0-dr")
                mod_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect raw_a.",
                        "expected_delivery": "Summary.",
                        "input_refs": [raw_a],
                        "operation_key": "mod-rt-check",
                        "capabilities": [METER_INGEST_CAP],
                        "method_choices": [],
                        "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report", python_transform.TOOL_NAME],
                        "sub_budget": {"api_calls": 2, "tokens": 2000, "worker_tasks": 1},
                    },
                    "open-mod-rt",
                )
                mod_a = s.bind(mod_open["task_id"])
                mod_ctx = s.call(mod_a, "gx_task_context", {}, "ctx-mod")
                self.assertIn("transform_runtime", mod_ctx)
                self.assertIn("runtime_env_sha256", mod_ctx["transform_runtime"])
                self.assertEqual(mod_ctx["transform_runtime"]["probed_packages"].get("numpy"), "1.26.4")
                s.call(mod_a, "gx_read_artifact", {"ref": raw_a}, "mod-read-a")
                s.report(mod_a, raw_a, text="Checked.")
                lead = s.next_actor("run")

                mod_ro_open = s.call(
                    lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 2,
                        "focus": "Read-only inspect raw_a.",
                        "expected_delivery": "Read-only summary.",
                        "input_refs": [raw_a],
                        "operation_key": "mod-rt-ro-check",
                        "capabilities": [],
                        "method_choices": [],
                        "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 2, "tokens": 2000, "worker_tasks": 1},
                    },
                    "open-mod-rt-ro",
                )
                mod_ro = s.bind(mod_ro_open["task_id"])
                mod_ro_ctx = s.call(mod_ro, "gx_task_context", {}, "ctx-mod-ro")
                self.assertNotIn("transform_runtime", mod_ro_ctx)
                s.call(mod_ro, "gx_read_artifact", {"ref": raw_a}, "mod-ro-read-a")
                s.report(mod_ro, raw_a, text="Read-only checked.")
                lead = s.next_actor("run")

                # 2. Experience #7: numpy + Bio ORIGIN_UNPROVEN vs VERIFIED_ORIGIN dual-side E2E
                nb_code = (
                    "import json, numpy as np, Bio\n"
                    "val = float(np.sum([1.0, 2.0, 3.0]))\n"
                    "json.dump({'sum': val, 'np': np.__version__, 'bio': Bio.__version__}, open(OUTPUT_PATH, 'w'))\n"
                )
                x_zero = s.call(lead, python_transform.TOOL_NAME, {"inputs": [], "output_filename": "pure_nb.json", "code": nb_code}, "nb-zero")
                x_chain = s.call(lead, python_transform.TOOL_NAME, {"inputs": [x_zero["artifact_ref"]], "output_filename": "chain_nb.json", "code": nb_code}, "nb-chain")
                x_ground = s.call(lead, python_transform.TOOL_NAME, {"inputs": [raw_a], "output_filename": "ground_nb.json", "code": nb_code}, "nb-ground")
                evq = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread)
                for ref in (x_zero["artifact_ref"], x_chain["artifact_ref"]):
                    self.assertEqual(evq.source(ref).reason_code, "ORIGIN_UNPROVEN")
                    with self.assertRaises(ScopeDenied) as cm_unp:
                        derived_handoff.require_origins(s.conn, s.run_id, [ref], recipient=lead.thread)
                    self.assertEqual(cm_unp.exception.details.get("reason"), "derived_origin_unavailable")
                self.assertEqual(evq.source(x_ground["artifact_ref"]).reason_code, "VERIFIED_ORIGIN")
                derived_handoff.require_origins(s.conn, s.run_id, [x_ground["artifact_ref"]], recipient=lead.thread)
                # Confirm dist:numpy and dist:biopython recorded on transform provenance for all 3 runs
                for ref in (x_zero["artifact_ref"], x_chain["artifact_ref"], x_ground["artifact_ref"]):
                    g_prov = json.loads(
                        s.conn.execute("SELECT provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=?", (s.run_id, ref)).fetchone()[0]
                    )
                    pkg_digs = g_prov.get("reader_package_digests") or {}
                    self.assertIn("dist:numpy", pkg_digs, f"Missing dist:numpy in {pkg_digs}")
                    self.assertIn("dist:biopython", pkg_digs, f"Missing dist:biopython in {pkg_digs}")

                # 3. Create 4 more grounded transforms (total 5 grounded > default limit 4!) + close Study 1
                authored_refs = [x_ground["artifact_ref"]]
                for i in range(4):
                    xi = s.call(
                        lead,
                        python_transform.TOOL_NAME,
                        {
                            "inputs": [raw_a],
                            "output_filename": f"grounded_{i}.json",
                            "code": f"import json\njson.dump({{'idx': {i}}}, open(OUTPUT_PATH, 'w'))\n",
                        },
                        f"g-xform-{i}",
                    )
                    authored_refs.append(xi["artifact_ref"])
                # Need a settled job to close cleanly
                d_ok = s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run formal ingest for clean study close.",
                            "evidence_refs": [raw_a],
                            "ops": [
                                _make_branch("b_cl", budget_jobs=2),
                                {
                                    "op": "add_node",
                                    "node": "local:ing",
                                    "branch": "local:b_cl",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_a}],
                                    "parameters": {},
                                    "question": "Ingest telemetry.",
                                },
                            ],
                        }
                    },
                    "d-cl",
                )
                ing_res = s.settle(d_ok["aliases"]["local:ing"])
                lead_cl = s.next_actor("run")
                s.call(
                    lead_cl,
                    v6_native.CLOSE,
                    {"conclusion": "Closed cleanly.", "evidence_refs": [raw_a, ing_res["result_ref"]], "stop_reason": "SCIENTIFIC_COMPLETION"},
                    "close-dr",
                )
                s.advance()
                run1_id = s.run_id

            # 4. Exercise real gx-p0 draft CLI end-to-end (incl. record_displayed_previews)!
            state_dir = ws / "state"
            # 4a. draft list: top-level 'drafts' (NOT 'runs'), all 5 grounded transforms (skipping zero-parent & ungrounded chain!), 7 fields, no script
            list_out = _run_cli("draft", "list", "--state", str(state_dir))
            self.assertEqual(list(list_out.keys()), ["drafts"])
            self.assertEqual(len(list_out["drafts"]), 5)
            expected_keys = {"run_id", "artifact_ref", "transform_id", "output_filename", "declared_input_slots", "source_identity_sha256", "revoked"}
            for item in list_out["drafts"]:
                self.assertEqual(set(item.keys()), expected_keys)
                self.assertNotIn("script", item)
                self.assertFalse(item["revoked"])
            self.assertEqual({d["artifact_ref"] for d in list_out["drafts"]}, set(authored_refs))

            # 4b. draft export WITHOUT --out -> exact legacy manifest (no grant_entry)
            exp_legacy = _run_cli("draft", "export", "--state", str(state_dir), "--run-id", run1_id, "--artifact-ref", authored_refs[0], "--draft-id", "d_orig")
            self.assertNotIn("grant_entry", exp_legacy)
            self.assertEqual(exp_legacy["draft_id"], "d_orig")

            # 4c. draft export --out refuses state files (gx.db)
            bad_out = _run_cli("draft", "export", "--state", str(state_dir), "--run-id", run1_id, "--artifact-ref", authored_refs[0], "--out", str(state_dir / "gx.db"), expect_ok=False)
            self.assertIn("distinct from workspace state files", bad_out["stderr"] + bad_out["stdout"])

            # 4d. draft export --out writes canonical manifest atomically & returns grant_entry with draft_sha256 != raw file byte sha
            out_file = td / "exports" / "d_orig.json"
            exp_out = _run_cli("draft", "export", "--state", str(state_dir), "--run-id", run1_id, "--artifact-ref", authored_refs[0], "--draft-id", "d_orig", "--out", str(out_file))
            self.assertTrue(out_file.is_file())
            file_bytes = out_file.read_bytes()
            self.assertEqual(json.loads(file_bytes.decode("utf-8")), exp_legacy)
            self.assertEqual(exp_out["grant_entry"], {"path": str(out_file.resolve()), "sha256": exp_legacy["draft_sha256"]})
            self.assertNotEqual(hashlib.sha256(file_bytes).hexdigest(), exp_legacy["draft_sha256"])

            # 4e. admit_grants from a DIFFERENT spec dir accepts grant_entry cleanly
            other_spec_dir = td / "other_spec_dir"
            other_spec_dir.mkdir()
            with closing(p0_cli.existing_db(state_dir, readonly=True)) as ro:
                admitted = project_drafts.admit_grants(
                    ro,
                    {"project": "step14-draft-rt", "harness_policy": harness_policy.VERSION, "project_drafts": [exp_out["grant_entry"]]},
                    base=other_spec_dir,
                    verify_live=True,
                )
                self.assertEqual(len(admitted), 1)
                self.assertEqual(admitted[0]["draft_sha256"], exp_legacy["draft_sha256"])

            # 4f. Single-target revoke --draft-file affects ONLY that target_run_id (global list stays revoked=False)
            rev_single = _run_cli("draft", "revoke", "--state", str(state_dir), "--draft-file", str(out_file), "--target-run-id", "run_other_only", "--reason", "scoped")
            self.assertEqual(rev_single["target_run_id"], "run_other_only")
            list_after_single = _run_cli("draft", "list", "--state", str(state_dir), "--run-id", run1_id)
            row0 = next(d for d in list_after_single["drafts"] if d["artifact_ref"] == authored_refs[0])
            self.assertFalse(row0["revoked"])
            with closing(p0_cli.existing_db(state_dir, readonly=True)) as ro:
                self.assertTrue(project_drafts.is_revoked(ro, exp_legacy["source_identity_sha256"], "run_other_only"))
                self.assertFalse(project_drafts.is_revoked(ro, exp_legacy["source_identity_sha256"], "run_unaffected"))

            # 4g. Global revoke --draft-file blocks BOTH original AND renamed re-export of same source identity!
            rev_global = _run_cli("draft", "revoke", "--state", str(state_dir), "--draft-file", str(out_file), "--reason", "global")
            self.assertIsNone(rev_global["target_run_id"])
            list_after_global = _run_cli("draft", "list", "--state", str(state_dir))
            row0_g = next(d for d in list_after_global["drafts"] if d["artifact_ref"] == authored_refs[0])
            self.assertTrue(row0_g["revoked"])
            renamed_file = td / "exports" / "renamed_copy.json"
            exp_renamed = _run_cli("draft", "export", "--state", str(state_dir), "--run-id", run1_id, "--artifact-ref", authored_refs[0], "--draft-id", "d_renamed_copy", "--out", str(renamed_file))
            self.assertEqual(exp_renamed["source_identity_sha256"], exp_legacy["source_identity_sha256"])
            with closing(p0_cli.existing_db(state_dir, readonly=True)) as ro:
                with self.assertRaises(ScopeDenied) as cm_rev:
                    project_drafts.admit_grants(
                        ro,
                        {"project": "step14-draft-rt", "harness_policy": harness_policy.VERSION, "project_drafts": [exp_renamed["grant_entry"]]},
                        verify_live=True,
                    )
                self.assertEqual(cm_rev.exception.details.get("reason"), "project_draft_revoked")

            # 4h. Codex R01 #4: multi-project workspace with GX_PROJECTS=step14-draft-rt MUST skip
            #     unrelated project pB instead of failing with PermissionDenied, while explicit --run-id pB fails,
            #     and empty --source-identity "" raises SchemaInvalid cleanly!
            with closing(p0_cli.existing_db(state_dir, readonly=False)) as rw:
                base_r = dict(rw.execute("SELECT * FROM runs WHERE run_id=?", (run1_id,)).fetchone())
                base_r["run_id"] = "run_unrelated_pb"
                base_r["project_ref"] = "unrelated-proj-pB"
                cols = list(base_r.keys())
                rw.execute(f"INSERT INTO runs({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", [base_r[c] for c in cols])
                rw.commit()
            scoped_list = _run_cli("draft", "list", "--state", str(state_dir), extra_env={"GX_PROJECTS": "step14-draft-rt"})
            self.assertEqual(len(scoped_list["drafts"]), 5)
            self.assertEqual({d["run_id"] for d in scoped_list["drafts"]}, {run1_id})
            denied_pb = _run_cli("draft", "list", "--state", str(state_dir), "--run-id", "run_unrelated_pb", expect_ok=False, extra_env={"GX_PROJECTS": "step14-draft-rt"})
            self.assertIn("PERMISSION_DENIED", denied_pb["stderr"] + denied_pb["stdout"])
            empty_sid = _run_cli("draft", "revoke", "--state", str(state_dir), "--source-identity", "", expect_ok=False)
            self.assertIn("SCHEMA_INVALID", empty_sid["stderr"] + empty_sid["stdout"])

    def test_05_yeast_enzyme_evidence_101_retirement_index_and_reinstall_isolation(self):
        """org.gx.yeast-enzyme-evidence/1.0.1 retired (118/84), 11 archived_methods intact,
        taxonomy/reference_only assets intact, verify-catalog ok, & reinstall never resurrects @2."""
        cfg_dir = HARNESS_ROOT / "config"
        wp = json.loads((cfg_dir / "workflow_packages.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(wp["plugins"]), 133)
        self.assertGreaterEqual(len(wp["archived_plugins"]), 84)
        active_paths = {p["path"] for p in wp["plugins"]}
        archived_paths = {p["path"] for p in wp["archived_plugins"]}
        self.assertNotIn("org.gx.yeast-enzyme-evidence/1.0.1", active_paths)
        self.assertIn("org.gx.yeast-enzyme-evidence/1.0.1", archived_paths)
        self.assertIn("org.gx.yeast-enzyme-evidence/1.0.0", active_paths)
        self.assertIn("org.gx.yeast-enzyme-evidence/1.1.0", active_paths)

        # ALL 12 archived_methods keys intact (11 prior + org.gx.meter-energy-audit/1.2.0), incl. the 3 protected keys
        am = wp["archived_methods"]
        self.assertEqual(len(am), 12)
        self.assertEqual(am["org.gx.yeast-enzyme-evidence/1.0.1"], ["yeast-enzyme-mcp@2", "yeast-reaction-index@2", "yeast-uniprot-record@2"])
        self.assertEqual(am["org.gx.eval-cards.macrocycle/1.0.0"], ["eval-macrocycle-interface-developability@1"])
        self.assertEqual(am["org.gx.eval-cards.macrocycle/1.1.0"], ["eval-macrocycle-orthogonal-consensus@2", "eval-macrocycle-interface-developability@2"])

        # Preserved package dir, taxonomy (3 @2 rows), & science_asset_inventory (5 reference_only cards)
        pkg_101 = HARNESS_ROOT / "plugins" / "installed" / "org.gx.yeast-enzyme-evidence" / "1.0.1"
        self.assertTrue(pkg_101.is_dir())
        mct = json.loads((cfg_dir / "method_card_taxonomy.json").read_text(encoding="utf-8"))
        mct_v2 = {e["capability_version"] for e in mct["entries"] if e.get("capability_version") in {"yeast-enzyme-mcp@2", "yeast-reaction-index@2", "yeast-uniprot-record@2"}}
        self.assertEqual(mct_v2, {"yeast-enzyme-mcp@2", "yeast-reaction-index@2", "yeast-uniprot-record@2"})
        ref_rows, _ = catalog_resources.reference_rows("all", set())
        y101_refs = [r for r in ref_rows if isinstance(r.get("native_relation"), dict) and r["native_relation"].get("provider") == "org.gx.yeast-enzyme-evidence@1.0.1"]
        self.assertEqual(len(y101_refs), 5)
        for r in y101_refs:
            self.assertEqual(r["status"], "reference_only")
            self.assertIsNone(r.get("provider"))
            self.assertFalse(r.get("execution_granted", False))

        # Static index counts + readonly verify-catalog
        idx = json.loads((cfg_dir / "static_catalog_index.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(idx["active_methods"]), 179)
        self.assertGreaterEqual(len(idx["archived_extra_methods"]), 102)
        self.assertEqual([m["capability_version"] for m in idx["active_methods"] if m.get("provider") == "org.gx.yeast-enzyme-evidence@1.0.1"], [])
        self.assertEqual(
            sorted(m["capability_version"] for m in idx["archived_extra_methods"] if m.get("provider") == "org.gx.yeast-enzyme-evidence@1.0.1"),
            ["yeast-enzyme-mcp@2", "yeast-reaction-index@2", "yeast-uniprot-record@2"],
        )
        ver_raw = subprocess.check_output(
            [sys.executable, "-B", "-m", "gx_core.p0.cli", "plugin", "verify-catalog"],
            cwd=HARNESS_ROOT,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(HARNESS_ROOT)},
            text=True,
        )
        ver_doc = json.loads(ver_raw)
        self.assertTrue(ver_doc["ok"], ver_doc)
        self.assertEqual(ver_doc["problems"], [])
        self.assertEqual(ver_doc["checked"]["active_packages"], len(wp["plugins"]))
        self.assertEqual(ver_doc["checked"]["archived_packages"], len(wp["archived_plugins"]))
        self.assertEqual(ver_doc["checked"]["static_catalog_index"], "valid")

        # Reinstall isolation test (Codex R01 counterexample): reinstalling 1.0.1 into an isolated config
        # MUST keep all 3 @2 methods retired (0 resurrected into active_methods)!
        with tempfile.TemporaryDirectory(prefix="gx_s14_reinstall_") as tmp:
            tmp_cfg = Path(tmp) / "config"
            shutil.copytree(cfg_dir, tmp_cfg)
            tmp_wp = tmp_cfg / "workflow_packages.json"
            tmp_install_root = HARNESS_ROOT / "plugins" / "installed"
            pin_101 = next(p["sha256"] for p in wp["archived_plugins"] if p["path"] == "org.gx.yeast-enzyme-evidence/1.0.1")
            plugin_cli._install(pkg_101, pin_101, tmp_install_root, tmp_wp)
            rebuilt = static_catalog_index.build_index(
                harness_root=HARNESS_ROOT,
                config_dir=tmp_cfg,
                install_root=tmp_install_root,
            )
            resurrected = [
                m["capability_version"]
                for m in rebuilt["active_methods"]
                if m.get("provider") == "org.gx.yeast-enzyme-evidence@1.0.1"
                or m["capability_version"] in {"yeast-enzyme-mcp@2", "yeast-reaction-index@2", "yeast-uniprot-record@2"}
            ]
            self.assertEqual(resurrected, [], f"Reinstall resurrected archived @2 methods: {resurrected}")
            self.assertEqual(len(rebuilt["active_methods"]), len(idx["active_methods"]))


if __name__ == "__main__":
    unittest.main()
