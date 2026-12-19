"""Step 17 Phase 5 Stage 5.3 Verification:
D5 binding (fixed + grouped ordered_array), narrow private_branch reuse key,
Recipes (prepare, 3-state _compatible_slot_meta, prediction-port-first dual-slot guard,
slice promoted object_type, macro setdefault both orders, untyped parity), and
project_drafts.export_draft(pin_input_object_types=False).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import budgets, config
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as capability_contract, environments, ladder, manifest as cap_manifest_mod, registry, shipped, storage
from gx_core.context import Ctx, Principal
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.governance import assets as gov_assets, checks, reviews
from gx_core.p0 import (
    capability_summary,
    project_drafts,
    recipe_views,
    v62_outputs,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_macro_recipes,
    v6_recipes,
)
from gx_core.persistence import records, store


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _activate_local_cap(case: unittest.TestCase, conn, deployment: Path, *, cap_id: str, ver: str,
                        argv: list[str], outputs: list[dict], contract_block: dict | None,
                        entry_code: str, parser_code: str, param_defaults: dict | None = None,
                        randomness: dict | None = None, env_id: str = "s53-py") -> dict:
    actor = "s53-test"
    ctx = Ctx(conn=conn, principal=Principal(subject=actor, scope="operator"), tool="tests")
    if not conn.execute("SELECT 1 FROM environments WHERE env_id=?", (env_id,)).fetchone():
        environments.register(conn, {"env_id": env_id, "kind": "SYSTEM_BINARY", "python_executable": sys.executable}, actor=actor)
    sdir = deployment / "adapters/local" / f"{cap_id}_{ver}"
    sdir.mkdir(parents=True, exist_ok=True)
    ep = sdir / "entry.py"
    pp = sdir / "parser.py"
    ep.write_text(entry_code, encoding="utf-8")
    pp.write_text(parser_code, encoding="utf-8")
    rel_e = f"adapters/local/{cap_id}_{ver}/entry.py"
    rel_p = f"adapters/local/{cap_id}_{ver}/parser.py"
    eref = registry.publish_script(ctx, rel_e)
    pref = registry.publish_script(ctx, rel_p)
    manifest_doc = {
        "capability_id": cap_id,
        "version": ver,
        "kind": "UTILITY",
        "env_id": env_id,
        "entry": {"argv_template": argv},
        "weights": [],
        "required_data": [],
        "resources": {"cpu_threads": 1, "wall_seconds": 30},
        "outputs": outputs,
        "method_card": {
            "family": cap_id,
            "objective": "test",
            "mechanism": "test",
            "estimator": "test",
            "training_data_lineage": "none",
            **({"applicable_domain": {"randomness": randomness}} if randomness else {}),
        },
        "source": {"path": f"{{harness}}/{rel_e}", "sha256": eref["sha256"]},
        "licence": "UNVERIFIED",
        "licence_basis": "test",
        "limitations": "test",
    }
    if param_defaults:
        manifest_doc["parameter_defaults"] = param_defaults
    if contract_block is not None:
        manifest_doc["applicable_domain"] = {"gx.method_contract/1": contract_block}
    cand = registry.register_candidate(ctx, {"entry_script": eref, "parser": pref, "manifest": manifest_doc})
    cap_ver = cand["capability_version"]
    subject = ladder.subject_of(registry.candidate(conn, cap_ver))
    reviewer = Ctx(conn=conn, tool="tests", principal=Principal(
        subject="fixture-reviewer", scope="operator", source="interactive_terminal",
    ))
    for scan in checks.run_checks(ctx, subject, ["scope_scan"]):
        for item in scan["diagnostics"]:
            checks.adjudicate(reviewer, check_run_id=scan["check_run_id"],
                              fingerprint=item["fingerprint"], decision="ACCEPTED", person=True, note="s53 fixture")
    reviews.record_human_review(reviewer, subject=subject, verdict="APPROVE", note="s53 fixture")
    ladder.advance(ctx, cap_ver)
    gov_assets.promote(ctx, cap_id, ver, "REVIEWED", cand["manifest_sha256"])
    deadline = time.monotonic() + 30
    while True:
        res = ladder.advance(ctx, cap_ver)
        if "still running" not in (res["stopped"] or ""):
            break
        case.assertLess(time.monotonic(), deadline, res["stopped"])
        time.sleep(0.1)
    case.assertIsNone(res["stopped"], res)
    for state in ("VALIDATED", "APPROVED", "ACTIVE"):
        gov_assets.promote(ctx, cap_id, ver, state, cand["manifest_sha256"])
    shipped.attach(ctx, cap_ver)
    return registry.candidate(conn, cap_ver)


class Step17Phase5Stage53Tests(unittest.TestCase):
    def test_01_d5_grouped_ordered_array_reverse_roles_untyped_and_wrong_type(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deployment = root / "deploy"
            deployment.mkdir()
            (deployment / "gx_core").symlink_to(HARNESS_ROOT / "gx_core", target_is_directory=True)
            db = root / "gx.db"
            conn = store.open_store(db)
            try:
                with patch.object(config, "HARNESS_ROOT", deployment), \
                     patch.object(cap_manifest_mod, "HARNESS_ROOT", deployment):
                    entry_code = (
                        "import argparse, json, pathlib\n"
                        "p = argparse.ArgumentParser()\n"
                        "p.add_argument('--mode', default='ok')\n"
                        "p.add_argument('--spec', required=True)\n"
                        "p.add_argument('--inputs', required=True)\n"
                        "p.add_argument('--out', required=True)\n"
                        "a = p.parse_args()\n"
                        "if a.mode == 'sleep': import time; time.sleep(30)\n"
                        "out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'order.json').write_text(json.dumps({'spec': json.loads(pathlib.Path(a.spec).read_text()), 'items': json.loads(a.inputs)}), encoding='utf-8')\n"
                    )
                    parser_code = (
                        "import json, os\n"
                        "ENTRYPOINT_PROBE = {'argv': ['{env.python}', '-I', '-B', '{entry_script}', '--help'], 'ok_exit_codes': [0], 'expect': '--inputs', 'timeout_seconds': 30}\n"
                        "def smoke_request(): return {'inputs': {'spec': {'filename': 's.json', 'text': '{\"k\":1}'}, 'input_a': {'filename': 'a.json', 'text': '{\"v\":1}'}}, 'parameters': {'mode': 'ok'}}\n"
                        "def slow_request(): return {'inputs': {'spec': {'filename': 's.json', 'text': '{\"k\":1}'}, 'input_a': {'filename': 'a.json', 'text': '{\"v\":1}'}}, 'parameters': {'mode': 'sleep'}, 'wall_seconds': 1}\n"
                        "def malformed_request(): return {'inputs': {'spec': {'filename': 's.json', 'text': '{\"k\":1}'}, 'input_a': {'filename': 'a.json', 'text': '{\"v\":1}'}}, 'parameters': {'mode': 'bad'}}\n"
                        "def validate_inputs(inputs, parameters): return [] if parameters.get('mode', 'ok') in ('ok', 'sleep') else ['bad mode']\n"
                        "def parse(job):\n"
                        "    d = json.loads(open(os.path.join(job['out_dir'], 'order.json')).read())\n"
                        "    return {'report': {'schema': 'gx.grouped_order/1', 'roles': [x['role'] for x in d['items']] if isinstance(d['items'], list) else sorted(d['items'])}}\n"
                        "def classify_failure(job): return None\n"
                    )
                    view = _activate_local_cap(
                        self, conn, deployment, cap_id="s53-grouped", ver="1",
                        argv=["{env.python}", "-I", "-B", "{entry_script}", "--mode", "{param.mode}",
                              "--spec", "{in.spec}", "--inputs", "{inputs.json}", "--out", "{out.dir}"],
                        outputs=[{"name": "report", "kind": "json_report", "required": True, "nature": "analysis"}],
                        contract_block={
                            "inputs_json_format": "ordered_array",
                            "grouped_item_object_type": "meter.time_series/1",
                            "input_slots": {"spec": {"object_type": "meter.spec/1"}},
                            "output_slots": {"report": {"object_type": "meter.balance_report/1"}},
                            "parameter_specs": {"mode": {"type": "str"}},
                        },
                        param_defaults={"mode": "ok"},
                        entry_code=entry_code, parser_code=parser_code,
                    )
                    cap = view["capability_version"]
                    bref = budgets.create_root(conn, run_id=None, actor="s53-test")
                    with store.transaction(conn) as tx:
                        run_id = records.create_run(tx, objective="grouped test", project_ref="p", actor="s53-test", budget_ref=bref)
                    assets = storage.artifact_service(conn)
                    ref_spec = assets.publish_bytes(namespace="t", rel_path="spec.json", kind="run_input",
                                                    data=b'{"tol":0.1}', run_id=run_id, media_type="application/json",
                                                    provenance={"role": "spec", "object_type": "meter.spec/1"}).artifact_ref
                    ref_west = assets.publish_bytes(namespace="t", rel_path="west.json", kind="run_input",
                                                    data=b'{"site":"W"}', run_id=run_id, media_type="application/json",
                                                    provenance={"role": "input_west", "object_type": "meter.time_series/1"}).artifact_ref
                    ref_east = assets.publish_bytes(namespace="t", rel_path="east.json", kind="run_input",
                                                    data=b'{"site":"E"}', run_id=run_id, media_type="application/json",
                                                    provenance={"role": "input_east", "object_type": "meter.time_series/1"}).artifact_ref
                    ref_untyped = assets.publish_bytes(namespace="t", rel_path="u.json", kind="run_input",
                                                       data=b'{"site":"U"}', run_id=run_id, media_type="application/json",
                                                       provenance={"role": "input_east"}).artifact_ref
                    ref_wrong = assets.publish_bytes(namespace="t", rel_path="bad.json", kind="run_input",
                                                     data=b'{"raw":1}', run_id=run_id, media_type="application/json",
                                                     provenance={"role": "input_east", "object_type": "meter.raw_telemetry/1"}).artifact_ref

                    # 1) Full match with reverse-alphabetical grouped roles (input_west before input_east): passes bind_inputs AND executes real Job!
                    bound_ok, _ = v6_jobs.bind_inputs(
                        conn, run_id, cap, view, [ref_spec, ref_west, ref_east], {"mode": "ok"},
                        writable=False, input_role_order=["spec", "input_west", "input_east"],
                    )
                    self.assertEqual(list(bound_ok.keys()), ["spec", "input_west", "input_east"])
                    with store.transaction(conn) as tx:
                        for st in ("AUDITING", "PLANNING", "ACTIVE"):
                            store.transition(tx, machine="run", subject_id=run_id, to_state=st, actor="s53-test")
                    from gx_core.jobs.service import JobService, PURPOSE_WORKFLOW
                    im_ok = assets.make_input_manifest(
                        namespace="t/im", run_id=run_id,
                        entries=[{"role": r, "artifact_ref": bound_ok[r]} for r in ("spec", "input_west", "input_east")],
                    )
                    j = JobService(conn, actor="s53-test").submit(
                        run_id=run_id, purpose=PURPOSE_WORKFLOW, input_manifest_ref=im_ok.artifact_ref,
                        capability_version=cap, parameters={"mode": "ok"}, idempotency_key="s53-grp-1",
                    )
                    done = JobService(conn, actor="s53-test").wait(j["job_id"], timeout_seconds=30)
                    self.assertEqual(done["status"], "SUCCEEDED", done.get("failure"))
                    rep_ref = {o["output_name"]: o["artifact_ref"] for o in done["outputs"]}["report"]
                    self.assertEqual(assets.read_json(rep_ref)["roles"], ["spec", "input_west", "input_east"])
                    self.assertEqual(assets.describe(rep_ref).get("object_type"), "meter.balance_report/1")

                    # 2) 1 untyped grouped item: passes bind_inputs (3-state None), AND capability_summary flags unverified_grouped_object_type!
                    bound_u, _ = v6_jobs.bind_inputs(
                        conn, run_id, cap, view, [ref_spec, ref_west, ref_untyped], {"mode": "ok"},
                        writable=False, input_role_order=["spec", "input_west", "input_east"],
                    )
                    self.assertEqual(bound_u["input_east"], ref_untyped)
                    mc = capability_contract.compile_contract(view["manifest"], capability_version=cap)
                    method_row = {
                        "kind": "method", "capability_version": cap,
                        "inputs": list(mc.ordered_fixed_roles),
                        "input_slot_specs": mc.catalog_slot_specs(),
                        "input_object_types": {"spec": "meter.spec/1"},
                        "grouped_inputs": {"item_object_type": "meter.time_series/1"},
                        "grouped_item_object_type": "meter.time_series/1",
                    }
                    fit_u = capability_summary.evaluate_material_fit(
                        method_row,
                        capability_summary.normalize_visible_materials({"materials": [
                            {"artifact_ref": ref_spec, "role": "spec", "name": "spec.json", "object_type": "meter.spec/1"},
                            {"artifact_ref": ref_west, "role": "input_west", "name": "west.json", "object_type": "meter.time_series/1"},
                            {"artifact_ref": ref_untyped, "role": "input_east", "name": "u.json"},
                        ]}),
                    )
                    self.assertEqual(fit_u["state"], "needs_binding")
                    self.assertIn("unverified_grouped_object_type", [r["reason"] for r in fit_u["slot_reasons"]])

                    # 3) 1 wrong-type grouped item at caller index 2 ('input_east'): fails loudly with exact role & caller position!
                    with self.assertRaises(SchemaInvalid) as cm_g:
                        v6_jobs.bind_inputs(
                            conn, run_id, cap, view, [ref_spec, ref_west, ref_wrong], {"mode": "ok"},
                            writable=False, input_role_order=["spec", "input_west", "input_east"],
                        )
                    self.assertEqual(cm_g.exception.details["reason"], "object_type_incompatible")
                    self.assertEqual(cm_g.exception.details["role"], "input_east")
                    self.assertEqual(cm_g.exception.details["input_index"], 2)
                    self.assertEqual(cm_g.exception.details["expected_object_type"], "meter.time_series/1")
                    self.assertEqual(cm_g.exception.details["actual_object_type"], "meter.raw_telemetry/1")

                    # 4) Wrong-type fixed slot ('spec') at caller index 0: fails loudly!
                    with self.assertRaises(SchemaInvalid) as cm_f:
                        v6_jobs.bind_inputs(
                            conn, run_id, cap, view, [ref_west, ref_west, ref_east], {"mode": "ok"},
                            writable=False, input_role_order=["spec", "input_west", "input_east"],
                        )
                    self.assertEqual(cm_f.exception.details["role"], "spec")
                    self.assertEqual(cm_f.exception.details["input_index"], 0)
                    self.assertEqual(cm_f.exception.details["expected_object_type"], "meter.spec/1")
                    self.assertEqual(cm_f.exception.details["actual_object_type"], "meter.time_series/1")
            finally:
                conn.close()

    def test_02_private_branch_reuse_key_four_row_matrix_and_untyped_legacy_parity(self):
        """4-row positive-first matrix via REAL v6_jobs node compilation, _reuse_scope, and settlement:
        1) typed, same branch, same refA -> 1 physical Job (REUSED, randomness=deterministic, private_branch, observation_inputs)
        2) typed, same branch, distinct refB with IDENTICAL bytes -> 2 physical Jobs (observation_inputs prevents aliasing)
        3) typed, same branch, same refA + independent_repeat=True -> 2 physical Jobs (independent_node)
        4) untyped legacy, same branch, distinct refA vs refB with IDENTICAL bytes -> 1 physical Job (REUSED, 0 observation_inputs)
        """
        from gx_core.native_release import native_state

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deployment = root / "deploy"
            deployment.mkdir()
            (deployment / "gx_core").symlink_to(HARNESS_ROOT / "gx_core", target_is_directory=True)
            seed_file = _write_json(root / "seed.json", {"site": "P", "kwh": 100.0})

            entry_code = (
                "import argparse, json, pathlib\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--mode', default='ok')\n"
                "p.add_argument('--data', required=True)\n"
                "p.add_argument('--out', required=True)\n"
                "a = p.parse_args()\n"
                "if a.mode == 'sleep': import time; time.sleep(30)\n"
                "out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                "(out / 'r.json').write_text(pathlib.Path(a.data).read_text(), encoding='utf-8')\n"
            )
            parser_code = (
                "import json, os\n"
                "ENTRYPOINT_PROBE = {'argv': ['{env.python}', '-I', '-B', '{entry_script}', '--help'], 'ok_exit_codes': [0], 'expect': '--data', 'timeout_seconds': 30}\n"
                "def smoke_request(): return {'inputs': {'data': {'filename': 'd.json', 'text': '{\"x\":1}'}}, 'parameters': {'mode': 'ok'}}\n"
                "def slow_request(): return {'inputs': {'data': {'filename': 'd.json', 'text': '{\"x\":1}'}}, 'parameters': {'mode': 'sleep'}, 'wall_seconds': 1}\n"
                "def malformed_request(): return {'inputs': {'data': {'filename': 'd.json', 'text': '{\"x\":1}'}}, 'parameters': {'mode': 'bad'}}\n"
                "def validate_inputs(inputs, parameters): return [] if parameters.get('mode', 'ok') in ('ok', 'sleep') else ['bad']\n"
                "def parse(job): return {'report': {'schema': 'gx.det/1', 'ok': True}}\n"
                "def classify_failure(job): return None\n"
            )
            argv = ["{env.python}", "-I", "-B", "{entry_script}", "--mode", "{param.mode}", "--data", "{in.data}", "--out", "{out.dir}"]
            outs = [{"name": "report", "kind": "json_report", "required": True, "nature": "analysis"}]
            test_case = self

            class _InProcessDetStudy(ResearchStudy):
                def _start_goal(self):
                    self.state.mkdir(parents=True, exist_ok=True)
                    with native_state(self.state):
                        conn = store.open_store(self.state / "gx.db")
                        try:
                            _activate_local_cap(
                                test_case, conn, deployment, cap_id="s53-det-typed", ver="1", argv=argv, outputs=outs,
                                contract_block={"input_slots": {"data": {"object_type": "meter.time_series/1"}},
                                                "parameter_specs": {"mode": {"type": "str"}}},
                                param_defaults={"mode": "ok"}, randomness={"mode": "deterministic"},
                                entry_code=entry_code, parser_code=parser_code,
                            )
                            _activate_local_cap(
                                test_case, conn, deployment, cap_id="s53-det-untyped", ver="1", argv=argv, outputs=outs,
                                contract_block={"parameter_specs": {"mode": {"type": "str"}}},
                                param_defaults={"mode": "ok"}, randomness={"mode": "deterministic"},
                                entry_code=entry_code, parser_code=parser_code,
                            )
                            from gx_core.p0 import capability_views, harness_policy, pi_method_scope
                            budget = {"job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
                                      "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}
                            spec = {
                                "project": "gx-research",
                                "mode": "goal",
                                "objective": "Verify real v6_jobs deterministic reuse scope and observation_inputs pinning.",
                                "research_effort": "quick",
                                "discovery_policy": capability_views.DISCOVERY_POLICY,
                                "harness_policy": harness_policy.VERSION,
                                "method_scope_policy": pi_method_scope.POLICY_WORKING_PLAN,
                                "capabilities": ["s53-det-typed@1", "s53-det-untyped@1"],
                                "input_files": [{"role": "seed", "path": str(seed_file), "media_type": "application/json"}],
                                "run_budget": budget,
                                "workspace_budget": budget,
                                "turn_token_budget": 1000,
                            }
                            v6_goal.start(conn, spec, run_key="s53-det-reuse", current=None)
                        finally:
                            conn.close()

            with patch.object(config, "HARNESS_ROOT", deployment), \
                 patch.object(cap_manifest_mod, "HARNESS_ROOT", deployment):
                with _InProcessDetStudy(root / "det_reuse_study") as s:
                    brief = s.brief(s.lead)
                    seed_ref = brief["materials"][0]["artifact_ref"]
                    # Create two DISTINCT branch-private derived_transform refs with IDENTICAL bytes
                    xf_a = s.call(s.lead, "gx_python_transform", {
                        "inputs": [seed_ref],
                        "code": "open(OUTPUT_PATH, 'wb').write(b'{\"site\":\"P\",\"kwh\":100.0}')",
                        "output_filename": "series_a.json",
                        "output_object_type": "meter.time_series/1",
                    }, "xf-a")
                    xf_b = s.call(s.lead, "gx_python_transform", {
                        "inputs": [seed_ref],
                        "code": "open(OUTPUT_PATH, 'wb').write(b'{\"site\":\"P\",\"kwh\":100.0}')",
                        "output_filename": "series_b.json",
                        "output_object_type": "meter.time_series/1",
                    }, "xf-b")
                    ref_a, ref_b = xf_a["artifact_ref"], xf_b["artifact_ref"]
                    self.assertNotEqual(ref_a, ref_b)
                    assets = storage.artifact_service(s.conn)
                    self.assertEqual(assets.describe(ref_a)["sha256"], assets.describe(ref_b)["sha256"])

                    def _wait_nodes(expected_count: int):
                        deadline = time.monotonic() + 45
                        while True:
                            s.advance()
                            rows = s.conn.execute(
                                "SELECT node_id, branch_id, status, job_id FROM v6_nodes WHERE run_id=? ORDER BY rowid",
                                (s.run_id,),
                            ).fetchall()
                            if len(rows) == expected_count and all(r["status"] in ("SUCCEEDED", "REUSED", "FAILED") for r in rows):
                                return [dict(r) for r in rows]
                            self.assertLess(time.monotonic(), deadline, [dict(r) for r in rows])
                            time.sleep(0.15)

                    # Round 1: seed physical jobs n_t1 (typed, ref_a) and n_u1 (untyped, ref_a) on same branch
                    dec1 = s.call(s.lead, "gx_decide_revision", {"decision": {
                        "mode": "amend", "rationale": "Run initial typed and untyped deterministic nodes on ref_a.",
                        "evidence_refs": [seed_ref, ref_a, ref_b],
                        "ops": [
                            {"op": "open_branch", "branch": "local:b1", "hypothesis": "Real reuse scope test",
                             "budget_limits": {"job_submissions": 10, "cpu_seconds": 600}},
                            {"op": "add_node", "branch": "local:b1", "node": "local:n_t1",
                             "capability": "s53-det-typed@1", "inputs": [ref_a], "parameters": {"mode": "ok"},
                             "depends_on": [], "question": "Typed run 1 on ref_a"},
                            {"op": "add_node", "branch": "local:b1", "node": "local:n_u1",
                             "capability": "s53-det-untyped@1", "inputs": [ref_a], "parameters": {"mode": "ok"},
                             "depends_on": [], "question": "Untyped run 1 on ref_a"},
                        ],
                    }}, "dec-reuse-1")
                    self.assertEqual(dec1.get("task_status"), "ACCEPTED", dec1)
                    r1 = _wait_nodes(2)
                    n_t1, n_u1 = r1[0], r1[1]
                    branch_id = n_t1["branch_id"]
                    self.assertEqual(n_t1["status"], "SUCCEEDED")
                    self.assertEqual(n_u1["status"], "SUCCEEDED")

                    # Round 2: add all 4 real reuse/separation probes on the same branch!
                    lead2 = s.next_actor("run")
                    dec2 = s.call(lead2, "gx_decide_revision", {"decision": {
                        "mode": "amend", "rationale": "Test same-ref reuse, distinct-ref separation, independent_repeat, and untyped legacy reuse.",
                        "evidence_refs": [seed_ref, ref_a, ref_b],
                        "ops": [
                            # Row 1: typed, same branch, same ref_a -> MUST REUSE n_t1's physical job!
                            {"op": "add_node", "branch": branch_id, "node": "local:n_t2_same",
                             "capability": "s53-det-typed@1", "inputs": [ref_a], "parameters": {"mode": "ok"},
                             "depends_on": [], "question": "Typed same-ref reuse"},
                            # Row 2: typed, same branch, distinct ref_b (identical bytes) -> MUST run NEW physical job!
                            {"op": "add_node", "branch": branch_id, "node": "local:n_t3_diffref",
                             "capability": "s53-det-typed@1", "inputs": [ref_b], "parameters": {"mode": "ok"},
                             "depends_on": [], "question": "Typed distinct-ref separation"},
                            # Row 3: typed, same branch, same ref_a + independent_repeat=True -> MUST run NEW physical job!
                            {"op": "add_node", "branch": branch_id, "node": "local:n_t4_indep",
                             "capability": "s53-det-typed@1", "inputs": [ref_a], "parameters": {"mode": "ok"},
                             "independent_repeat": True,
                             "depends_on": [], "question": "Typed independent repeat"},
                            # Row 4: untyped legacy, same branch, distinct ref_b (identical bytes) -> MUST REUSE n_u1's physical job!
                            {"op": "add_node", "branch": branch_id, "node": "local:n_u2_diffref",
                             "capability": "s53-det-untyped@1", "inputs": [ref_b], "parameters": {"mode": "ok"},
                             "depends_on": [], "question": "Untyped legacy reuse"},
                        ],
                    }}, "dec-reuse-2")
                    self.assertEqual(dec2.get("task_status"), "ACCEPTED", dec2)
                    r2 = _wait_nodes(6)
                    n_t2, n_t3, n_t4, n_u2 = r2[2], r2[3], r2[4], r2[5]

                    def _ident(node_id: str) -> dict:
                        row = s.conn.execute(
                            "SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (node_id,)
                        ).fetchone()
                        self.assertIsNotNone(row, f"missing v6_job_attempts row for {node_id}")
                        return json.loads(row[0])

                    id_t1, id_t2, id_t3, id_t4 = _ident(n_t1["node_id"]), _ident(n_t2["node_id"]), _ident(n_t3["node_id"]), _ident(n_t4["node_id"])
                    id_u1, id_u2 = _ident(n_u1["node_id"]), _ident(n_u2["node_id"])

                    # Verify real randomness declaration was picked up (never unknown!)
                    for ident in (id_t1, id_t2, id_t3, id_t4, id_u1, id_u2):
                        self.assertEqual(ident["version"], 2)
                        self.assertEqual(ident["randomness"], [{"mode": "deterministic"}], ident)

                    # Row 1: typed same ref_a -> REUSED single physical job!
                    self.assertEqual(n_t2["status"], "REUSED", n_t2)
                    self.assertEqual(n_t2["job_id"], n_t1["job_id"])
                    self.assertEqual(id_t1.get("private_branch"), branch_id)
                    self.assertEqual(id_t1.get("observation_inputs"), {"data": ref_a})

                    # Row 2: typed distinct ref_b (same bytes) -> NEW physical job!
                    self.assertEqual(n_t3["status"], "SUCCEEDED", n_t3)
                    self.assertNotEqual(n_t3["job_id"], n_t1["job_id"])
                    self.assertEqual(id_t3.get("private_branch"), branch_id)
                    self.assertEqual(id_t3.get("observation_inputs"), {"data": ref_b})

                    # Row 3: typed independent_repeat=True -> independent_node, NEW physical job!
                    self.assertEqual(n_t4["status"], "SUCCEEDED", n_t4)
                    self.assertNotEqual(n_t4["job_id"], n_t1["job_id"])
                    self.assertEqual(id_t4.get("independent_node"), n_t4["node_id"])
                    self.assertNotIn("private_branch", id_t4)

                    # Row 4: untyped legacy distinct ref_b (same bytes) -> REUSED single physical job, 0 observation_inputs!
                    self.assertEqual(n_u2["status"], "REUSED", n_u2)
                    self.assertEqual(n_u2["job_id"], n_u1["job_id"])
                    self.assertEqual(id_u1.get("private_branch"), branch_id)
                    self.assertNotIn("observation_inputs", id_u1)
                    self.assertNotIn("observation_inputs", id_u2)

    def test_03_compatible_slot_meta_three_state_slice_macro_setdefault_and_dual_port_prediction_first(self):
        # 1) _compatible_slot_meta three-state object_type & combined notes
        exp = {"kind": "job_output", "media_type": "application/json", "object_type": "meter.time_series/1"}
        ok1, n1 = v6_recipes._compatible_slot_meta(
            {"kind": "job_output", "media_type": "application/json", "object_type": "meter.time_series/1"}, exp, is_derived=False
        )
        self.assertTrue(ok1); self.assertIsNone(n1)
        ok2, n2 = v6_recipes._compatible_slot_meta(
            {"kind": "derived_transform", "media_type": "application/json", "object_type": "meter.time_series/1"}, exp, is_derived=True
        )
        self.assertTrue(ok2); self.assertIn("compatible_json_kind:job_output->derived_transform", n2); self.assertIn("object_type_self_declared_unverified", n2)
        ok3, n3 = v6_recipes._compatible_slot_meta(
            {"kind": "run_input", "media_type": "application/json"}, exp, is_derived=False
        )
        self.assertTrue(ok3); self.assertIn("object_type_unverified", n3)
        ok4, n4 = v6_recipes._compatible_slot_meta(
            {"kind": "job_output", "media_type": "application/json", "object_type": "meter.raw_telemetry/1"}, exp, is_derived=False
        )
        self.assertFalse(ok4); self.assertEqual(n4, "object_type_mismatch")

        # 2) recipe_views.slice_recipe preserves object_type on promoted external inputs
        defn = {
            "schema": "gx.research-recipe/2",
            "title": "Meter Pipeline",
            "inputs": {
                "raw": {"kind": "run_input", "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                "spec": {"kind": "run_input", "media_type": "application/json", "object_type": "meter.spec/1"},
            },
            "steps": [
                {"slot": "ingest", "capability": "meter-telemetry-ingest@3", "method_digest": "d1",
                 "inputs": [{"input": "raw"}], "depends_on": [], "parameters": {},
                 "outputs": [{"name": "series.json", "kind": "job_output", "nature": "observed", "object_type": "meter.time_series/1"}]},
                {"slot": "balance", "capability": "meter-energy-balance@3", "method_digest": "d2",
                 "inputs": [{"step": "ingest", "output": "series.json"}, {"input": "spec"}],
                 "depends_on": ["ingest"], "parameters": {},
                 "outputs": [{"name": "balance_report", "kind": "json_report", "nature": "analysis", "object_type": "meter.balance_report/1"}]},
            ],
        }
        sliced = recipe_views.slice_recipe(defn, "dig1", ["balance"], reference="meter@1")
        promoted = list(sliced["promoted_external_inputs"].values())
        self.assertEqual(len(promoted), 1)
        self.assertEqual(promoted[0].get("object_type"), "meter.time_series/1")

        # 3) v6_macro_recipes.py:124 uses setdefault (never clobbers Job object_type/consumers regardless of order)
        src_macro = (HARNESS_ROOT / "gx_core/p0/v6_macro_recipes.py").read_text(encoding="utf-8")
        self.assertIn('required.setdefault(name, {"kind": meta["kind"], "media_type": meta["media_type"]})', src_macro)
        # Job-first order: Job sets object_type + consumers; Module setdefault preserves both
        req_jf = {"raw": {"kind": "run_input", "media_type": "application/json", "object_type": "meter.raw_telemetry/1", "consumers": [{"step": "ingest"}]}}
        req_jf.setdefault("raw", {"kind": "run_input", "media_type": "application/json"})
        self.assertEqual(req_jf["raw"]["object_type"], "meter.raw_telemetry/1")
        self.assertEqual(req_jf["raw"]["consumers"], [{"step": "ingest"}])
        # Module-first order: Module sets base dict; Job setdefault enriches in place
        req_mf = {}
        req_mf.setdefault("raw", {"kind": "run_input", "media_type": "application/json"})
        e = req_mf.setdefault("raw", {"kind": "run_input", "media_type": "application/json"})
        e["object_type"] = "meter.raw_telemetry/1"
        self.assertEqual(req_mf["raw"]["object_type"], "meter.raw_telemetry/1")

        # 4) Codex R03 Counterexample #2: single external Recipe slot feeding BOTH analysis step + prediction port
        #    When caller supplies a derived_transform with CORRUPTED non-JSON body + WRONG object_type,
        #    ScopeDenied(derived_transform_not_prediction) MUST fire BEFORE _compatible_slot_meta & provider.validate!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = _write_json(root / "seed.json", {"ok": 1})
            with ResearchStudy(
                root / "dual_port_study",
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": [shipped.ARTIFACT_ANALYSIS],
                    "input_files": [{"role": "seed", "path": str(f1), "media_type": "application/json"}],
                },
            ) as s:
                brief = s.brief(s.lead)
                ref_seed = brief["materials"][0]["artifact_ref"]
                # Create a derived_transform with corrupted non-JSON bytes AND wrong object_type
                res_x = s.call(s.lead, "gx_python_transform", {
                    "inputs": [ref_seed],
                    "code": "open(OUTPUT_PATH, 'w').write('{NOT_VALID_JSON')",
                    "output_filename": "corrupt.txt",
                    "output_object_type": "meter.wrong_type/1",
                }, "xf-corrupt")
                ref_corrupt = res_x["artifact_ref"]

                fake_def = {
                    "schema": "gx.research-recipe/2",
                    "reference": "dual-port@1",
                    "title": "Dual Port Test",
                    "inputs": {"shared": {"kind": "job_output", "media_type": "application/json", "object_type": "bio.pdb_structure/1"}},
                    "steps": [
                        {"slot": "s1_analysis", "capability": "analysis-cap@1", "method_digest": "d1",
                         "inputs": [{"input": "shared"}], "input_role_order": ["structure"],
                         "outputs": [{"name": "out1", "kind": "json_report"}], "depends_on": [], "parameters": {}, "question": "q1"},
                        {"slot": "s2_pred", "capability": "pred-consumer@1", "method_digest": "d2",
                         "inputs": [{"input": "shared"}], "input_role_order": ["prediction_in"],
                         "outputs": [{"name": "out2", "kind": "json_report"}], "depends_on": [], "parameters": {}, "question": "q2"},
                    ],
                }
                dig = ids.sha256_of_obj(fake_def)
                with store.transaction(s.conn) as tx:
                    tx.execute("INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                               ("dual-port@1", dig, ids.canonical_json(fake_def), s.run_id, "{}"))

                def _fake_resolve(conn, rid, cap, *, selectable_scope=None):
                    if cap == "analysis-cap@1":
                        return {"entry": {"argv_template": ["{in.structure}"]}, "outputs": []}, None, True
                    return {"entry": {"argv_template": ["{in.prediction_in}"]}, "outputs": [],
                            "applicable_domain": {"gx.port_contracts/1": {"prediction_in": {"requires_nature": "model_prediction"}}}}, None, True

                from gx_core.p0 import prerequisites
                orig_profile = prerequisites._contract_profile
                def _fake_profile(method, role):
                    if role == "prediction_in":
                        return {"is_prediction_port": True, "input_port": "prediction_in"}
                    return {"is_prediction_port": False, "input_port": role}

                with patch.object(v6_recipes, "_preview_method_resolution", side_effect=_fake_resolve), \
                     patch.object(prerequisites, "_contract_profile", side_effect=_fake_profile):
                    with self.assertRaises(ScopeDenied) as cm_pred:
                        v6_recipes.instantiate(
                            s.conn, s.run_id,
                            {"recipe": "dual-port@1", "digest": dig, "branch": "local:b1", "prefix": "p", "inputs": {"shared": ref_corrupt}},
                        )
                self.assertEqual(cm_pred.exception.details.get("reason"), "derived_transform_not_prediction")
                self.assertEqual(cm_pred.exception.details.get("role"), "prediction_in")

    def test_04_project_drafts_pin_input_object_types_false_preserves_key_and_source_identity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = _write_json(root / "raw.json", {"site": "P", "v": 1})
            with ResearchStudy(
                root / "draft_study",
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": [shipped.ARTIFACT_ANALYSIS],
                    "input_files": [
                        {"role": "raw_telemetry", "path": str(f1), "media_type": "application/json", "object_type": "meter.raw_telemetry/1"},
                    ],
                },
            ) as s:
                brief = s.brief(s.lead)
                ref_raw = brief["materials"][0]["artifact_ref"]
                res_x = s.call(s.lead, "gx_python_transform", {
                    "inputs": [ref_raw],
                    "input_roles": {"raw": ref_raw},
                    "code": "import json; d=json.load(open(INPUT_BY_ROLE['raw']['path'])); json.dump({'v': d['v']}, open(OUTPUT_PATH, 'w'))",
                    "output_filename": "clean.json",
                    "output_object_type": "meter.time_series/1",
                }, "xf-draft")
                ref_x = res_x["artifact_ref"]
                # Close the run cleanly via close_run + advance so project_drafts.export_draft verifies the sealed source
                close_res = s.call(s.lead, "gx_decide_revision", {"decision": {
                    "mode": "amend", "rationale": "Done.",
                    "evidence_refs": [ref_raw, ref_x],
                    "ops": [{"op": "close_run", "reason": "Done.", "claim_refs": [], "unresolved": []}],
                }}, "dec-close")
                self.assertEqual(close_res.get("task_status"), "ACCEPTED")
                s.advance()

                pinned = project_drafts.export_draft(s.conn, s.run_id, ref_x)
                unpinned = project_drafts.export_draft(s.conn, s.run_id, ref_x, pin_input_object_types=False)
                self.assertEqual(pinned["declared_input_slots"][0]["object_type"], "meter.raw_telemetry/1")
                self.assertIn("object_type", unpinned["declared_input_slots"][0])
                self.assertIsNone(unpinned["declared_input_slots"][0]["object_type"])
                self.assertNotEqual(pinned["draft_sha256"], unpinned["draft_sha256"])
                self.assertEqual(pinned["source_identity_sha256"], unpinned["source_identity_sha256"])
                # Both pass validate_draft
                project_drafts.validate_draft(pinned, expected_sha256=pinned["draft_sha256"])
                project_drafts.validate_draft(unpinned, expected_sha256=unpinned["draft_sha256"])


if __name__ == "__main__":
    unittest.main()
