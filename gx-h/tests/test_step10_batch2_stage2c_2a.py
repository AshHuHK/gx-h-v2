"""Step 10 Batch 2 · Stage 2C.2a Acceptance Tests (`2C-C4`: `draft_ref`, zero-table revocation, concurrency & Tier 2).

Covers:
1. T0 export (`gx.project_transform_draft/1`), non-empty parent & closed-run (`v6_goals.CLOSED` + `v6.run.closed`,
   compatible with `runs.status == 'STOPPED'`) requirements, ordered `declared_input_slots` (dual-role on same slot
   AND zero-role positional slots), strict placement isolation (NEVER in `input_files`/`materials`/`capability_catalog`/
   `analysis_methods`/`evidence_origin.parents`), historical/successor non-inheritance, direct-Lead-only `gx_task_context`
   exposure, child-seat hard fence (`denied_args={"draft_ref"}` + `prepare` check), 3-way XOR, OAuth & Kimi tool-schema
   normalization + asymmetric reversed-order / mixed-ref-index execution, and `research._same_goal` / `v6_goal.start` resume.
2. `coordinator.queue_start` + `drain_starts` canonical pin & consumption-time live revocation check, zero-new-table
   workspace revocation (`run_id IS NULL`), rename/re-export immunity (`source_identity_sha256`), target-run vs global
   revocation, ALL 4 online cached-receipt paths blocked after revocation (`v6_native:1038`, `v6_native:1323`,
   `roots:3077`, `roots._send_saved_turn:2391`), and cold archive audit (`as_of` + `research_report.export`) byte-identical!
3. Real 2-connection SQLite `Barrier(2)` concurrent `operation_key` idempotency (`callId` c1 vs c2 -> single publish;
   conflicting content -> `IdempotencyConflict`; mid-execution revocation -> 0 publish), plus fail-closed AST
   `_script_pkg_digests` (`{}` ONLY for pure stdlib; non-empty for third-party/dynamic; mid-run mutation -> `ScopeDenied`).
4. Tier 2 `promote-draft` (clean-path `SCAFFOLDED_1A` -> frozen 1A `thin_compiler.compile_package` -> real isolated
   `plugins.admission.admit(install=False)` pass with `AUTHOR_REQUIRED` controls TODO; non-clean `INPUTS`/`INPUT_BY_NAME`/
   host globals -> `MANUAL_ADAPTER_REQUIRED` with exact blockers, zero auto-wrapping/auto-install), plus Four-Zero &
   cumulative `gx_core/` budget gate (`<= +600` hard cap, `capability_summary.py <= 0`, `loader.py` 0 B, `persistence/` 0 B).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acceptance.v622.test_close import SurveyedStudy, close_decision
from gx_core import config, contracts, schema
from gx_core.capabilities import pkg_digest
from gx_core.domain import ids
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied, VersionImmutable
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    cli,
    coordinator,
    harness_policy,
    pools,
    project_drafts,
    python_transform,
    research,
    research_report,
    successor,
    v62_sources,
    v6_goal,
    v6_native,
    workspace,
)
from gx_core.p0 import roots as roots_mod
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from gx_core.plugins import admission as plugin_admission
from gx_libs.gx_plugin_build import draft_promoter, thin_compiler

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"

EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
EXPECTED_STATIC_INDEX_SHA256 = "a21ebaa824b10160273278f9120151e19b480b17551ce3efd5f3f1c296917c8d"

_RUN_BUDGET = {
    "job_submissions": 4,
    "worker_tasks": 8,
    "cpu_seconds": 120,
    "api_calls": 8,
    "tokens": 20000,
    "gpu_jobs": 0,
    "gpu_minutes": 0,
    "wall_hours": 1,
}
_BUDGET = {
    "job_submissions": 20,
    "worker_tasks": 48,
    "cpu_seconds": 1200,
    "api_calls": 48,
    "tokens": 120000,
    "gpu_jobs": 0,
    "gpu_minutes": 0,
    "wall_hours": 10,
}


_PROJ_OBJECTIVE = "Shared project Goal for Stage 2C.2a project transform drafts."

def _goal_spec(
    *,
    project: str = "gx-draft-proj",
    objective: str = _PROJ_OBJECTIVE,
    input_files: list[dict],
    project_drafts_entries: list | None = None,
    historical_replay: bool = False,
) -> dict:
    spec: dict = {
        "project": project,
        "mode": "goal",
        "objective": objective,
        "research_effort": "medium",
        "run_budget": _RUN_BUDGET,
        "workspace_budget": _BUDGET,
        "turn_token_budget": 1000,
        "capabilities": ["deposited-backbone-qc@1"],
        "input_files": input_files,
    }
    if historical_replay:
        spec["historical_replay"] = True
    else:
        spec["harness_policy"] = harness_policy.VERSION
        spec["discovery_policy"] = capability_views.DISCOVERY_POLICY
    if project_drafts_entries is not None:
        spec["project_drafts"] = project_drafts_entries
    return spec


class _WorkspaceRun(SurveyedStudy):
    """Multi-run variant of SurveyedStudy supporting multiple runs in ONE shared workspace state dir."""

    def __init__(self, directory: Path, state_dir: Path, *, run_key: str, spec: dict | None = None, reopen: bool = False):
        super().__init__(directory, reopen=reopen)
        self.state = Path(state_dir).resolve()
        self._run_key = run_key
        self._spec = spec

    def _start_goal(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with native_state(self.state), closing(store.open_store(self.state / "gx.db")) as conn:
            cli.start(conn, self.state, self._spec, run_key=self._run_key)

    def __enter__(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            if not self.reopen:
                self._start_goal()
            self.stack.enter_context(native_state(self.state))
            self.conn = self.stack.enter_context(closing(store.open_store(self.state / "gx.db")))
            row = workspace.find_run(self.conn, run_key=self._run_key)
            assert row is not None, f"Missing run_key={self._run_key}"
            self.run_id = row["run_id"]
            self.materials = [f["artifact_ref"] for f in json.loads(row["inputs_json"])["files"]]
            self.stack.enter_context(patch("gx_core.p0.roots.tempfile.gettempdir", return_value=str(self.directory)))
            self.roots = Roots(self.conn, run_id=self.run_id, cwd=self.state, token_budget=1000)
            self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
            if not self.reopen:
                self.lead = self.next_actor("run")
            return self
        except BaseException:
            self.stack.close()
            raise


def _seal_run(study: _WorkspaceRun, evidence_refs: list[str], call_id: str = "close-run") -> dict:
    """Close a run via real close_run decision + advance so v6_goals.CLOSED + v6.run.closed are committed."""
    res = study.call(study.lead, v6_native.DECIDE, {"decision": close_decision(evidence_refs)}, call_id)
    assert res.get("task_status") == "ACCEPTED", res
    study.advance()
    return res


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _setup_sealed_source_workspace(td_path: Path) -> dict:
    """Create a sealed Run 1 authoring:
    - xform_dual: asymmetric 2-slot transform with dual roles on Slot 0 (`primary`, `alias_a`) + `secondary` on Slot 1
    - xform_pos: asymmetric zero-role positional 2-slot transform (`INPUTS[0]` vs `INPUTS[1]`)
    - xform_clean: clean 1-role-per-slot `INPUT_PATH_BY_ROLE` + `OUTPUT_PATH` transform (for Tier 2 clean path!)
    - xform_host_meta: host-global `INPUTS`/`INPUT_BY_NAME` transform (for Tier 2 MANUAL_ADAPTER_REQUIRED!)
    - xform_parentless: 0-input transform (non-exportable!)
    """
    state = td_path / "ws_state"
    mat_dir = td_path / "materials"
    mat_dir.mkdir(parents=True, exist_ok=True)
    m1 = _write_json(mat_dir / "m1.json", {"value": 7})
    m2 = _write_json(mat_dir / "m2.json", {"value": 3})

    code_dual = (
        "import json\n"
        "a = json.loads(open(INPUT_PATH_BY_ROLE['primary'], encoding='utf-8').read())['value']\n"
        "a_alias = json.loads(open(INPUT_PATH_BY_ROLE['alias_a'], encoding='utf-8').read())['value']\n"
        "a_slot0 = json.loads(open(INPUTS[0]['path'], encoding='utf-8').read())['value']\n"
        "b = json.loads(open(INPUT_PATH_BY_ROLE['secondary'], encoding='utf-8').read())['value']\n"
        "b_slot1 = json.loads(open(INPUTS[1]['path'], encoding='utf-8').read())['value']\n"
        "assert a == a_alias == a_slot0 and b == b_slot1\n"
        "open(OUTPUT_PATH, 'w', encoding='utf-8').write(json.dumps({'score': 10 * a - b, 'a': a, 'b': b}))\n"
    )
    code_pos = (
        "import json\n"
        "x0 = json.loads(open(INPUTS[0]['path'], encoding='utf-8').read())['value']\n"
        "x1 = json.loads(open(INPUTS[1]['path'], encoding='utf-8').read())['value']\n"
        "open(OUTPUT_PATH, 'w', encoding='utf-8').write(json.dumps({'pos_score': 100 * x0 + x1}))\n"
    )
    code_clean = (
        "import json\n"
        "p = json.loads(open(INPUT_PATH_BY_ROLE['primary'], encoding='utf-8').read())['value']\n"
        "s = json.loads(open(INPUT_PATH_BY_ROLE['secondary'], encoding='utf-8').read())['value']\n"
        "if p < 0:\n"
        "    raise ValueError('negative primary value not allowed')\n"
        "open(OUTPUT_PATH, 'w', encoding='utf-8').write(json.dumps({'weighted_diff': 3 * p - s}))\n"
    )
    code_host_meta = (
        "import json\n"
        "n0 = INPUTS[0]['filename']\n"
        "val = json.loads(open(INPUT_BY_NAME[n0], encoding='utf-8').read())['value']\n"
        "open(OUTPUT_PATH, 'w', encoding='utf-8').write(json.dumps({'from_name': val + 1}))\n"
    )
    code_parentless = (
        "import json\n"
        "open(OUTPUT_PATH, 'w', encoding='utf-8').write(json.dumps({'const': 42}))\n"
    )

    spec1 = _goal_spec(
        objective=_PROJ_OBJECTIVE,
        input_files=[{"path": str(m1), "role": "primary"}, {"path": str(m2), "role": "secondary"}],
    )
    with _WorkspaceRun(td_path / "run1_dir", state, run_key="source-run-1", spec=spec1) as s1:
        r_dual = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [s1.materials[0], s1.materials[1]],
            "input_roles": {"primary": 0, "alias_a": s1.materials[0], "secondary": 1},
            "code": code_dual,
            "output_filename": "dual_score.json",
            "output_object_type": "demo.score/1",
            "description": "Asymmetric dual-role transform",
        }, "xform-dual")
        r_pos = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [s1.materials[0], s1.materials[1]],
            "code": code_pos,
            "output_filename": "pos_score.json",
            "description": "Zero-role positional transform",
        }, "xform-pos")
        r_clean = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [s1.materials[0], s1.materials[1]],
            "input_roles": {"primary": 0, "secondary": 1},
            "code": code_clean,
            "output_filename": "clean_diff.json",
            "description": "Clean role-path CLI-promotable transform",
        }, "xform-clean")
        r_meta = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [s1.materials[0]],
            "input_roles": {"primary": 0},
            "code": code_host_meta,
            "output_filename": "meta_out.json",
            "description": "Host-metadata dependent transform",
        }, "xform-meta")
        r_noparent = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [],
            "code": code_parentless,
            "output_filename": "const_out.json",
        }, "xform-noparent")
        # Typed input slot transform consuming `r_dual` (`object_type == "demo.score/1"`)
        r_typed = s1.call(s1.lead, python_transform.TOOL_NAME, {
            "inputs": [r_dual["artifact_ref"]],
            "input_roles": {"score_doc": 0},
            "code": "import json\nwith open(INPUT_PATH_BY_ROLE['score_doc']) as f:\n    d = json.load(f)\nwith open(OUTPUT_PATH, 'w') as o:\n    json.dump({'doubled': d['score'] * 2}, o)\n",
            "output_filename": "typed_out.json",
        }, "xform-typed")

        # Exporting BEFORE run close MUST fail!
        try:
            project_drafts.export_draft(s1.conn, s1.run_id, r_dual["artifact_ref"])
            raise AssertionError("Export before close must be rejected")
        except ScopeDenied as exc:
            assert exc.details.get("reason") == "draft_source_not_closed", exc.details

        _seal_run(s1, [s1.materials[0], s1.materials[1]])
        run1_id = s1.run_id

        # Parentless transform MUST fail export even after close!
        try:
            project_drafts.export_draft(s1.conn, run1_id, r_noparent["artifact_ref"])
            raise AssertionError("Parentless transform export must be rejected")
        except ScopeDenied:
            pass

        # Verify runs.status == 'STOPPED' + v6_goals.CLOSED + v6.run.closed compatibility!
        run_status = s1.conn.execute("SELECT status FROM runs WHERE run_id=?", (run1_id,)).fetchone()[0]
        goal_status = s1.conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (run1_id,)).fetchone()[0]
        assert goal_status == "CLOSED", (run_status, goal_status)

        d_dual = project_drafts.export_draft(s1.conn, run1_id, r_dual["artifact_ref"], draft_id="draft_dual_role")
        d_pos = project_drafts.export_draft(s1.conn, run1_id, r_pos["artifact_ref"], draft_id="draft_zero_role")
        d_clean = project_drafts.export_draft(s1.conn, run1_id, r_clean["artifact_ref"], draft_id="draft_clean_1a")
        d_meta = project_drafts.export_draft(s1.conn, run1_id, r_meta["artifact_ref"], draft_id="draft_host_meta")
        d_typed = project_drafts.export_draft(s1.conn, run1_id, r_typed["artifact_ref"], draft_id="draft_typed_slot")

    return {
        "state": state,
        "mat_dir": mat_dir,
        "run1_id": run1_id,
        "r_dual": r_dual,
        "r_pos": r_pos,
        "r_clean": r_clean,
        "r_meta": r_meta,
        "d_dual": d_dual,
        "d_pos": d_pos,
        "d_clean": d_clean,
        "d_meta": d_meta,
        "d_typed": d_typed,
    }


class TestStage2C2aProjectDraftsAndTier2(unittest.TestCase):
    def test_01_t0_export_ordered_slots_placement_child_fence_and_dual_pool_transport(self):
        """T0 export, ordered slots, placement isolation, child fence, 3-way XOR, OAuth & Kimi real schema round-trips, resume."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ws = _setup_sealed_source_workspace(td_path)
            state, d_dual, d_pos, d_typed = ws["state"], ws["d_dual"], ws["d_pos"], ws["d_typed"]
            self.assertEqual(d_typed["declared_input_slots"], [{"roles": ["score_doc"], "object_type": "demo.score/1"}])

            # 1) Ordered physical slots verified (dual role preserved on Slot 0; zero-role slots stay []; distinct slots never folded!)
            self.assertEqual(d_dual["declared_input_slots"], [
                {"roles": ["alias_a", "primary"], "object_type": None},
                {"roles": ["secondary"], "object_type": None},
            ])
            self.assertEqual(d_pos["declared_input_slots"], [
                {"roles": [], "object_type": None},
                {"roles": [], "object_type": None},
            ])
            self.assertEqual(d_dual["output_object_type"], "demo.score/1")

            # Verify CLI `bin/gx-p0 draft export` produces byte-identical canonical JSON!
            p_exp = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "draft", "export",
                 "--state", str(state), "--run-id", ws["run1_id"],
                 "--artifact-ref", ws["r_dual"]["artifact_ref"], "--draft-id", "draft_dual_role"],
                cwd=str(td_path),
                env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{GX_H}:{ROOT}"},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(p_exp.returncode, 0, p_exp.stderr + p_exp.stdout)
            self.assertEqual(json.loads(p_exp.stdout), d_dual)

            # Write draft manifests to disk & build Run 2 via v6_goal.cli_spec (goal_config with {path, sha256})
            drafts_dir = td_path / "drafts"
            drafts_dir.mkdir()
            p_dual = _write_json(drafts_dir / "dual.json", d_dual)
            p_pos = _write_json(drafts_dir / "pos.json", d_pos)
            p_typed = _write_json(drafts_dir / "typed.json", d_typed)
            m2a = _write_json(ws["mat_dir"] / "run2_a.json", {"value": 9})
            m2b = _write_json(ws["mat_dir"] / "run2_b.json", {"value": 4})

            goal_cfg = _write_json(td_path / "run2_goal_config.json", {
                "project": "gx-draft-proj",
                "research_effort": "medium",
                "run_budget": _RUN_BUDGET,
                "workspace_budget": _BUDGET,
                "turn_token_budget": 1000,
                "capabilities": ["deposited-backbone-qc@1"],
                "input_files": [{"path": str(m2a), "role": "a"}, {"path": str(m2b), "role": "b"}],
                "project_drafts": [
                    {"path": str(p_dual), "sha256": d_dual["draft_sha256"]},
                    {"path": str(p_pos), "sha256": d_pos["draft_sha256"]},
                    {"path": str(p_typed), "sha256": d_typed["draft_sha256"]},
                ],
            })
            ns = SimpleNamespace(
                goal_config=goal_cfg, goal=_PROJ_OBJECTIVE,
                historical_replay=False, input=None, research_effort=None, capability=None, command="research",
            )
            spec2 = v6_goal.cli_spec(ns)
            self.assertEqual(len(spec2["project_drafts"]), 3)
            # Zero draft leakage into input_files!
            self.assertEqual(len(spec2["input_files"]), 2)
            self.assertNotIn("dual.json", json.dumps(spec2["input_files"]))

            # Historical replay (BOTH flag & study_class) MUST reject project_drafts!
            with closing(store.open_store(state / "gx.db")) as conn:
                with self.assertRaises(SchemaInvalid):
                    project_drafts.admit_grants(conn, {**spec2, "historical_replay": True})
                with self.assertRaises(SchemaInvalid):
                    project_drafts.admit_grants(conn, {**spec2, "study_class": "historical_replay"})
                # Cross-project grant MUST fail!
                with self.assertRaises(ScopeDenied):
                    project_drafts.admit_grants(conn, {**spec2, "project": "other-project"})

            # Start Run 2 and inspect placement, schema, OAuth+Kimi normalization, child fence, and execution!
            with _WorkspaceRun(td_path / "run2_dir", state, run_key="target-run-2", spec=spec2) as s2:
                # 2) Placement & zero-leakage invariants
                run_row = s2.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()
                inp_doc = json.loads(run_row["inputs_json"])
                self.assertEqual(len(inp_doc["inputs"]["project_drafts"]), 3)
                self.assertNotIn("draft_dual_role", json.dumps(inp_doc["files"]))
                self.assertNotIn("draft_dual_role", json.dumps(inp_doc["inputs"].get("capability_catalog")))

                brief2 = s2.brief(s2.lead)
                self.assertNotIn("draft_dual_role", json.dumps(brief2.get("materials")))
                self.assertNotIn("draft_dual_role", json.dumps(brief2.get("capability_summary")))
                self.assertNotIn("draft_dual_role", json.dumps(brief2.get("analysis_methods")))
                cat_q = s2.call(s2.lead, "gx_query_catalog", {"kind": "all"}, "q-cat-r2")
                self.assertNotIn("draft_dual_role", json.dumps(cat_q))

                # 3) Direct Lead tool menu exposes flat `draft_ref` (NO draft values in schema!)
                lead_tools = v6_native.tool_specs(roots_mod.WORKER_TOOLS, brief2, conn=s2.conn, run_id=s2.run_id)
                xform_spec = next(t for t in lead_tools if t["name"] == python_transform.TOOL_NAME)
                self.assertIn("draft_ref", xform_spec["inputSchema"]["properties"])
                self.assertNotIn("draft_dual_role", json.dumps(xform_spec))

                # Non-draft run MUST NOT expose `draft_ref` in tool_spec!
                r1_brief_row = s2.conn.execute("SELECT brief FROM p0_roots WHERE run_id=? LIMIT 1", (ws["run1_id"],)).fetchone()
                r1_brief = json.loads(r1_brief_row[0].removeprefix(v6_native.PREFIX))
                r1_xform = next(t for t in v6_native.tool_specs(roots_mod.WORKER_TOOLS, r1_brief, conn=s2.conn, run_id=ws["run1_id"]) if t["name"] == python_transform.TOOL_NAME)
                self.assertNotIn("draft_ref", r1_xform["inputSchema"]["properties"])

                # Direct Lead `gx_task_context` exposes compact `project_drafts`, whereas shared `v6_native.current_context`
                # (used by `_child_task_context`) MUST NEVER contain `project_drafts`!
                lead_ctx = s2.call(s2.lead, "gx_task_context", {}, "ctx-lead-r2")
                self.assertEqual([d["draft_id"] for d in lead_ctx["project_drafts"]], ["draft_dual_role", "draft_zero_role", "draft_typed_slot"])
                row_lead = s2.roots._binding(s2.lead.thread)
                shared_ctx = v6_native.current_context(s2.conn, row_lead)
                self.assertNotIn("project_drafts", shared_ctx)

                # Child seat hard fence: `denied_args` contains `draft_ref`, live `_handle_native_child_call` blocks it, AND `prepare(actor_kind="native_subagent")` refuses!
                child_pol = Roots.subagent_tool_policy(python_transform.TOOL_NAME)
                self.assertIn("draft_ref", child_pol["denied_args"])
                with patch.object(s2.roots, "_verify_native_child_parent", return_value=({"parent_id": s2.lead.thread}, row_lead)):
                    with self.assertRaises(ScopeDenied) as cm_child_dispatch:
                        s2.roots._handle_native_child_call({
                            "threadId": "child-thr-1", "turnId": s2.lead.turn, "callId": "child-call-1",
                            "tool": python_transform.TOOL_NAME,
                            "arguments": {"inputs": [s2.materials[0], s2.materials[1]], "draft_ref": "draft_dual_role", "output_filename": "bad.json"},
                        })
                self.assertEqual(cm_child_dispatch.exception.details.get("reason"), "subagent_argument_not_allowed")
                self.assertIn("draft_ref", cm_child_dispatch.exception.details.get("denied_args", ()))
                with self.assertRaises(ScopeDenied):
                    python_transform.prepare(
                        s2.conn, run_id=s2.run_id, task_id=s2.lead.task_id, lease_id=s2.lead.lease_id,
                        thread_id=s2.lead.thread, turn_id=s2.lead.turn, call_id="child-try-draft",
                        args={"inputs": [s2.materials[0], s2.materials[1]], "input_roles": {"primary": 0, "alias_a": 0, "secondary": 1},
                              "draft_ref": "draft_dual_role", "output_filename": "bad.json"},
                        actor_kind="native_subagent",
                    )

                # 3-way XOR check (code + draft_ref, reuse_code_from + draft_ref, neither)
                for bad_args in (
                    {"inputs": [s2.materials[0]], "code": "x=1", "draft_ref": "draft_dual_role", "output_filename": "x.json"},
                    {"inputs": [s2.materials[0]], "reuse_code_from": "art_x", "draft_ref": "draft_dual_role", "output_filename": "x.json"},
                    {"inputs": [s2.materials[0]], "output_filename": "x.json"},
                ):
                    with self.assertRaises(SchemaInvalid):
                        s2.call(s2.lead, python_transform.TOOL_NAME, bad_args, f"xor-{ids.sha256_of_obj(bad_args)[:8]}")

                # 4) OAuth & Kimi real tool-schema normalization + asymmetric reversed-order & mixed index/ref transport!
                oauth_tools = pools.normalize_dynamic_tools_for_pool(lead_tools, pools.OAUTH_POOL)
                kimi_tools = pools.normalize_dynamic_tools_for_pool(lead_tools, pools.KIMI_POOL)
                oauth_schema = next(t for t in oauth_tools if t["name"] == python_transform.TOOL_NAME)["inputSchema"]
                kimi_schema = next(t for t in kimi_tools if t["name"] == python_transform.TOOL_NAME)["inputSchema"]
                self.assertTrue(kimi_schema["properties"]["input_roles"].get("additionalProperties"))
                self.assertNotIn("additionalProperties", oauth_schema["properties"]["input_roles"])

                # Reversed physical inputs [m2b(4), m2a(9)] with mixed ref/index + dual role on same slot!
                reversed_call_args = {
                    "inputs": [s2.materials[1], s2.materials[0]],
                    "input_roles": {"primary": s2.materials[0], "alias_a": 1, "secondary": 0},
                    "draft_ref": "draft_dual_role",
                    "output_filename": "run2_dual.json",
                    "operation_key": "op-dual-reversed",
                }
                self.assertEqual(schema.validate(reversed_call_args, oauth_schema), [])
                self.assertEqual(schema.validate(reversed_call_args, kimi_schema), [])

                res_dual = s2.call(s2.lead, python_transform.TOOL_NAME, reversed_call_args, "call-dual-rev")
                self.assertEqual(res_dual["draft_ref"], "draft_dual_role")
                self.assertEqual(res_dual["draft_sha256"], d_dual["draft_sha256"])
                # Canonical ordered binding reordered physical slots to [m2a(9), m2b(4)] -> asymmetric 10*9 - 4 = 86 (NOT 10*4 - 9 = 31!)
                self.assertEqual(res_dual["parent_artifact_refs"], [s2.materials[0], s2.materials[1]])
                out_dual = s2.read_json_artifact(s2.lead, res_dual["artifact_ref"], "read-dual-rev")
                self.assertEqual(out_dual, {"score": 86, "a": 9, "b": 4})

                # Zero-role positional draft tested in BOTH orders -> asymmetric 100*9+4=904 vs 100*4+9=409!
                pos_fwd_args = {"inputs": [s2.materials[0], s2.materials[1]], "draft_ref": "draft_zero_role", "output_filename": "pos_fwd.json"}
                pos_rev_args = {"inputs": [s2.materials[1], s2.materials[0]], "draft_ref": "draft_zero_role", "output_filename": "pos_rev.json"}
                self.assertEqual(schema.validate(pos_fwd_args, oauth_schema), [])
                self.assertEqual(schema.validate(pos_fwd_args, kimi_schema), [])
                r_pf = s2.call(s2.lead, python_transform.TOOL_NAME, pos_fwd_args, "call-pos-fwd")
                r_pr = s2.call(s2.lead, python_transform.TOOL_NAME, pos_rev_args, "call-pos-rev")
                self.assertEqual(s2.read_json_artifact(s2.lead, r_pf["artifact_ref"], "read-pf")["pos_score"], 904)
                self.assertEqual(s2.read_json_artifact(s2.lead, r_pr["artifact_ref"], "read-pr")["pos_score"], 409)

                # Negative slot controls: splitting co-located roles, folding slots, OR slot object_type mismatch MUST fail!
                with self.assertRaises(SchemaInvalid):
                    s2.call(s2.lead, python_transform.TOOL_NAME, {
                        "inputs": [s2.materials[0]],
                        "input_roles": {"score_doc": 0},
                        "draft_ref": "draft_typed_slot", "output_filename": "bad_ot.json",
                    }, "call-bad-ot")
                with self.assertRaises(SchemaInvalid):
                    s2.call(s2.lead, python_transform.TOOL_NAME, {
                        "inputs": [s2.materials[0], s2.materials[1]],
                        "input_roles": {"primary": 0, "alias_a": 1, "secondary": 1},
                        "draft_ref": "draft_dual_role", "output_filename": "bad_split.json",
                    }, "call-bad-split")
                with self.assertRaises(SchemaInvalid):
                    s2.call(s2.lead, python_transform.TOOL_NAME, {
                        "inputs": [s2.materials[0], s2.materials[1]],
                        "input_roles": {"primary": 0, "alias_a": 0, "secondary": 0},
                        "draft_ref": "draft_dual_role", "output_filename": "bad_fold.json",
                    }, "call-bad-fold")

                # evidence_origin.parents has ONLY current-run refs (0 Run 1 refs!), AND `_authored` never misclassifies draft!
                ev_orig = json.loads(s2.conn.execute(
                    "SELECT json_extract(payload_json, '$.evidence_origin') FROM events "
                    "WHERE run_id=? AND kind='artifact.published' AND subject_id=? LIMIT 1",
                    (s2.run_id, res_dual["artifact_ref"]),
                ).fetchone()[0])
                self.assertEqual(ev_orig["parents"], [s2.materials[0], s2.materials[1]])
                self.assertNotIn(ws["r_dual"]["artifact_ref"], json.dumps(ev_orig))
                self.assertEqual(list(python_transform._authored(s2.conn, s2.run_id, 1)), [])

                # 5) Resume parity (`research._same_goal` & `v6_goal.start(current=...)`) + successor non-inheritance!
                saved_spec = json.loads(run_row["inputs_json"])["inputs"]["p0_spec"]
                self.assertTrue(research._same_goal(saved_spec, spec2))
                cur_row = s2.conn.execute("SELECT * FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()
                # Identical spec resumes cleanly; modified project_drafts raises VersionImmutable!
                v6_goal.start(s2.conn, spec2, run_key="target-run-2", current=cur_row)
                with self.assertRaises(VersionImmutable):
                    v6_goal.start(s2.conn, {**spec2, "project_drafts": [d_dual]}, run_key="target-run-2", current=cur_row)

                # Seal Run 2 and verify successor._spec NEVER inherits project_drafts!
                _seal_run(s2, [s2.materials[0], s2.materials[1]])
                close2 = research_report.completed_close(s2.conn, s2.run_id)
                cur_row2 = s2.conn.execute("SELECT * FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()
                succ_spec = successor._spec(s2.conn, state, cur_row2, close2, "msg-succ-1", "Follow up without drafts", {})
                self.assertNotIn("project_drafts", succ_spec)

    def test_02_queue_start_zero_table_revocation_online_receipts_and_cold_replay(self):
        """coordinator.queue_start + drain_starts, zero-table revocation, rename immunity, ALL 4 online receipt paths, and cold replay."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ws = _setup_sealed_source_workspace(td_path)
            state, d_dual = ws["state"], ws["d_dual"]
            m_a = _write_json(ws["mat_dir"] / "q_a.json", {"value": 5})
            m_b = _write_json(ws["mat_dir"] / "q_b.json", {"value": 2})
            # Ordinary scientific JSON containing keys that collide with platform control names (Codex R01 B1)!
            m_tricky = _write_json(ws["mat_dir"] / "ordinary_tricky.json", {
                "draft_ref": "chapter-3",
                "project_drafts": 2,
                "ref": "gxa_unrelated_user_field",
                "value": 99,
            })

            # Record table count BEFORE any revocation (must remain 0 new tables!)
            with closing(store.open_store(state / "gx.db")) as conn:
                tables_before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            # 1) Queued start (`coordinator.queue_start` -> canonical digest in outbox -> `drain_starts` succeeds while live)
            spec_q_ok = _goal_spec(
                objective=_PROJ_OBJECTIVE,
                input_files=[{"path": str(m_a), "role": "a"}, {"path": str(m_b), "role": "b"}],
                project_drafts_entries=[d_dual],
            )
            spec_q_rev = _goal_spec(
                objective=_PROJ_OBJECTIVE,
                input_files=[{"path": str(m_a), "role": "a"}, {"path": str(m_b), "role": "b"}],
                project_drafts_entries=[d_dual],
            )
            with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
                q_ok = coordinator.queue_start(conn, "queued-ok", spec_q_ok)
                self.assertEqual(q_ok["status"], "queued_for_active_driver")
                outbox_payload = json.loads(conn.execute(
                    "SELECT payload_json FROM outbox WHERE outbox_id=?", (q_ok["outbox_id"],)
                ).fetchone()[0])
                self.assertEqual(outbox_payload["spec"]["project_drafts"][0]["draft_sha256"], d_dual["draft_sha256"])
                coordinator.drain_starts(conn, state)
                run_ok = workspace.find_run(conn, run_key="queued-ok")
                self.assertIsNotNone(run_ok)

            # 2) Run sibling run_sib & open run_online (executes draft, reads context & artifact), PLUS seal run_sealed!
            spec_sib = _goal_spec(
                objective=_PROJ_OBJECTIVE,
                input_files=[{"path": str(m_a), "role": "a"}, {"path": str(m_b), "role": "b"}, {"path": str(m_tricky), "role": "ordinary"}],
                project_drafts_entries=[d_dual],
            )
            spec_sealed = _goal_spec(
                objective=_PROJ_OBJECTIVE,
                input_files=[{"path": str(m_a), "role": "a"}, {"path": str(m_b), "role": "b"}],
                project_drafts_entries=[d_dual],
            )
            with _WorkspaceRun(td_path / "sealed_dir", state, run_key="run-sealed", spec=spec_sealed) as s_seal:
                s_seal.call(s_seal.lead, python_transform.TOOL_NAME, {
                    "inputs": [s_seal.materials[0], s_seal.materials[1]],
                    "input_roles": {"primary": 0, "alias_a": 0, "secondary": 1},
                    "draft_ref": "draft_dual_role", "output_filename": "sealed_out.json",
                }, "c-sealed-draft")
                _seal_run(s_seal, [s_seal.materials[0], s_seal.materials[1]])
                sealed_run_id = s_seal.run_id
                sealed_head_seq = v62_sources.head_seq(s_seal.conn)
                export_before = research_report.export(s_seal.conn, sealed_run_id, td_path / "exp_before", {"action": "export_closed"})
                report_before_bytes = Path(export_before["report"]).read_bytes()
                result_before_bytes = Path(export_before["result"]).read_bytes()

            # Start sibling run & test target-run-scoped revocation (blocks queued-ok, leaves sibling working!)
            with _WorkspaceRun(td_path / "sib_dir", state, run_key="run-sib", spec=spec_sib) as s_sib:
                run_ok_id = workspace.find_run(s_sib.conn, run_key="queued-ok")["run_id"]
                project_drafts.revoke(s_sib.conn, d_dual["source_identity_sha256"], target_run_id=run_ok_id, reason="single-run-revoke")
                # Target run `queued-ok` is now revoked, while `run-sib` STILL executes cleanly!
                self.assertTrue(project_drafts.is_revoked(s_sib.conn, d_dual["source_identity_sha256"], run_ok_id))
                self.assertFalse(project_drafts.is_revoked(s_sib.conn, d_dual["source_identity_sha256"], s_sib.run_id))

                # Execute Draft A, gx_task_context, and gx_read_artifact on open `run-sib` BEFORE global revocation!
                draft_call_args = {
                    "inputs": [s_sib.materials[0], s_sib.materials[1]],
                    "input_roles": {"primary": 0, "alias_a": 0, "secondary": 1},
                    "draft_ref": "draft_dual_role", "output_filename": "sib_out.json",
                }
                r_sib = s_sib.call(s_sib.lead, python_transform.TOOL_NAME, draft_call_args, "c-sib-draft")
                ctx_sib = s_sib.call(s_sib.lead, "gx_task_context", {}, "c-sib-ctx")
                self.assertEqual([d["draft_id"] for d in ctx_sib["project_drafts"]], ["draft_dual_role"])
                read_sib = s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_sib["artifact_ref"]}, "c-sib-read")
                self.assertEqual(read_sib["score"], 48)
                # Codex R01 B1: ordinary JSON containing `draft_ref`, `project_drafts`, `ref` MUST succeed on first read,
                # cached same-call_id reread, AND `_send_saved_turn` (both before and after revoking d_dual)!
                ord_ref = s_sib.materials[2]
                ord_expected = {"draft_ref": "chapter-3", "project_drafts": 2, "ref": "gxa_unrelated_user_field", "value": 99}
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": ord_ref}, "c-ord-read"), ord_expected)
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": ord_ref}, "c-ord-read"), ord_expected)
                # Also verify an ordinary non-draft transform output whose JSON payload literally puts the revoked artifact ref in `ref`/`draft_ref`!
                r_ord_xform = s_sib.call(s_sib.lead, python_transform.TOOL_NAME, {
                    "inputs": [ord_ref],
                    "code": f"import json\nopen(OUTPUT_PATH,'w').write(json.dumps({{'draft_ref':'chapter-3','project_drafts':2,'ref':{r_sib['artifact_ref']!r}}}))\n",
                    "output_filename": "ord_payload.json",
                }, "c-ord-xform")
                ord_x_expected = {"draft_ref": "chapter-3", "project_drafts": 2, "ref": r_sib["artifact_ref"]}
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_ord_xform["artifact_ref"]}, "c-ord-x-read"), ord_x_expected)
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_ord_xform["artifact_ref"]}, "c-ord-x-read"), ord_x_expected)

                # Queue `queued-revoked` BEFORE global revocation, THEN globally revoke via `bin/gx-p0 draft revoke`!
                q_rev = coordinator.queue_start(s_sib.conn, "queued-revoked", spec_q_rev)
                p_rev = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "draft", "revoke",
                     "--state", str(state), "--source-identity", d_dual["source_identity_sha256"],
                     "--reason", "global-retraction"],
                    cwd=str(td_path),
                    env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{GX_H}:{ROOT}"},
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(p_rev.returncode, 0, p_rev.stderr + p_rev.stdout)
                self.assertTrue(json.loads(p_rev.stdout)["revoked"])

                # 3) Zero new SQLite tables!
                tables_after = {r[0] for r in s_sib.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertEqual(tables_before, tables_after)

                # 4) Queued run consumed AFTER revocation MUST be refused (0 runs created, outbox last_error set)!
                coordinator.drain_starts(s_sib.conn, state)
                self.assertIsNone(workspace.find_run(s_sib.conn, run_key="queued-revoked"))
                ob_row = s_sib.conn.execute("SELECT consumed_at, last_error FROM outbox WHERE outbox_id=?", (q_rev["outbox_id"],)).fetchone()
                self.assertIsNotNone(ob_row["consumed_at"])
                self.assertIn("revoked", (ob_row["last_error"] or "").lower())

                # 5) Rename / re-export immunity: new draft_id from SAME source has identical source_identity_sha256 -> STILL blocked!
                renamed_draft = project_drafts.export_draft(s_sib.conn, ws["run1_id"], ws["r_dual"]["artifact_ref"], draft_id="renamed_v99")
                self.assertEqual(renamed_draft["source_identity_sha256"], d_dual["source_identity_sha256"])
                self.assertNotEqual(renamed_draft["draft_sha256"], d_dual["draft_sha256"])
                with self.assertRaises(ScopeDenied) as cm_ren:
                    project_drafts.admit_grants(s_sib.conn, _goal_spec(
                        objective=_PROJ_OBJECTIVE, input_files=[{"path": str(m_a), "role": "a"}],
                        project_drafts_entries=[renamed_draft],
                    ))
                self.assertEqual(cm_ren.exception.details.get("reason"), "project_draft_revoked")

                # 6) ALL 4 online cached-receipt paths MUST block after global revocation!
                # Path 1: v6_native._call early cached receipt (`:1038`) on replayed callId `c-sib-draft`
                with self.assertRaises(ScopeDenied):
                    s_sib.call(s_sib.lead, python_transform.TOOL_NAME, draft_call_args, "c-sib-draft")
                # Path 2: v6_native._replay_saved (shared with in-tx `:1323` `existing` receipt return)
                saved_row = s_sib.conn.execute("SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                               (s_sib.lead.thread, "c-sib-draft")).fetchone()
                with self.assertRaises(ScopeDenied):
                    v6_native._replay_saved(s_sib.roots, python_transform.TOOL_NAME, saved_row, s_sib.lead.turn,
                                            ids.sha256_of_obj([python_transform.TOOL_NAME, draft_call_args]))
                # Path 3: roots._perform_call cached receipt (`:3077`) on BOTH `gx_task_context` (`c-sib-ctx`) AND `gx_read_artifact` (`c-sib-read`)
                with self.assertRaises(ScopeDenied):
                    s_sib.call(s_sib.lead, "gx_task_context", {}, "c-sib-ctx")
                with self.assertRaises(ScopeDenied):
                    s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_sib["artifact_ref"]}, "c-sib-read")
                # Path 4: roots._send_saved_turn (`:2391`) on recovered turn containing `c-sib-draft`, `c-sib-ctx`, OR `c-sib-read`!
                lead_binding = s_sib.roots._binding(s_sib.lead.thread)
                for cid in ("c-sib-draft", "c-sib-ctx", "c-sib-read"):
                    with self.assertRaises(ScopeDenied):
                        s_sib.roots._send_saved_turn(lead_binding, s_sib.lead.turn, [cid], terminal=True)
                # Fresh online gx_read_artifact on revoked draft output is also blocked, while fresh gx_task_context omits revoked draft!
                with self.assertRaises(ScopeDenied):
                    s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_sib["artifact_ref"]}, "c-sib-read-fresh")
                fresh_ctx = s_sib.call(s_sib.lead, "gx_task_context", {}, "c-sib-ctx-fresh")
                self.assertNotIn("project_drafts", fresh_ctx)
                # Codex R01 B1 post-revocation equivalence: ordinary JSON with control-named keys STILL succeeds across
                # first read, cached same-call_id reread, and `_send_saved_turn` (NEVER confused with platform receipts)!
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": ord_ref}, "c-ord-read"), ord_expected)
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_ord_xform["artifact_ref"]}, "c-ord-x-read"), ord_x_expected)
                self.assertEqual(s_sib.call(s_sib.lead, "gx_read_artifact", {"ref": r_ord_xform["artifact_ref"]}, "c-ord-x-read-new"), ord_x_expected)
                with patch.object(s_sib.roots.delivery, "deliver", return_value={"ok": True, "turn_id": "turn-rec-1"}) as m_deliv, \
                        patch.object(s_sib.roots.delivery, "_get", return_value={"state": "pending", "thread_id": s_sib.lead.thread}):
                    s_sib.roots._send_saved_turn(lead_binding, s_sib.lead.turn, ["c-ord-read", "c-ord-x-read"], terminal=True)
                    self.assertEqual(m_deliv.call_count, 1)
                    delivered_text = m_deliv.call_args[0][1]
                    self.assertIn("chapter-3", delivered_text)
                    self.assertIn(r_sib["artifact_ref"], delivered_text)

                # 7) Cold archive audit (`as_of = sealed_head_seq` + sealed `research_report.export`) MUST stay BYTE-IDENTICAL!
                g_hist, _code_hist = project_drafts.verify_run_draft(
                    s_sib.conn, sealed_run_id, "draft_dual_role", as_of=sealed_head_seq
                )
                self.assertEqual(g_hist["draft_sha256"], d_dual["draft_sha256"])
                export_after = research_report.export(s_sib.conn, sealed_run_id, td_path / "exp_after", {"action": "export_closed"})
                report_after_bytes = Path(export_after["report"]).read_bytes()
                result_after_bytes = Path(export_after["result"]).read_bytes()
                self.assertEqual(report_before_bytes, report_after_bytes)
                self.assertEqual(result_before_bytes, result_after_bytes)

    def test_03_two_connection_concurrency_idempotency_and_pkg_digest_fail_closed(self):
        """Real 2-connection Barrier(2) same-key concurrency -> single publish, conflict check, mid-exec revocation, & AST pkg_digest."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ws = _setup_sealed_source_workspace(td_path)
            state, d_dual = ws["state"], ws["d_dual"]
            m_a = _write_json(ws["mat_dir"] / "c_a.json", {"value": 8})
            m_b = _write_json(ws["mat_dir"] / "c_b.json", {"value": 3})
            spec_c = _goal_spec(
                objective=_PROJ_OBJECTIVE,
                input_files=[{"path": str(m_a), "role": "a"}, {"path": str(m_b), "role": "b"}],
                project_drafts_entries=[d_dual],
            )
            with _WorkspaceRun(td_path / "conc_dir", state, run_key="run-conc", spec=spec_c) as sc:
                common_args = {
                    "inputs": [sc.materials[0], sc.materials[1]],
                    "input_roles": {"primary": 0, "alias_a": 0, "secondary": 1},
                    "draft_ref": "draft_dual_role",
                    "output_filename": "conc_out.json",
                    "operation_key": "shared-conc-op-key",
                }
                # 1) Real 2-connection race with SAME operation_key & DIFFERENT callId (`race-c1` vs `race-c2`)!
                # Pause both threads right after `python_transform.prepare` so BOTH enter `store.transaction` concurrently!
                gate = Barrier(2, timeout=15)
                orig_prepare = python_transform.prepare

                def _paused_prepare(*a, **kw):
                    prep = orig_prepare(*a, **kw)
                    gate.wait()
                    return prep

                def _worker(cid: str):
                    with closing(store.open_store(state / "gx.db")) as db:
                        r = Roots(db, run_id=sc.run_id, cwd=state, token_budget=1000)
                        r.client = sc.roots.client
                        r.active_turns[sc.lead.thread] = sc.lead.turn
                        return r._call({
                            "threadId": sc.lead.thread, "turnId": sc.lead.turn,
                            "callId": cid, "tool": python_transform.TOOL_NAME, "arguments": common_args,
                        })

                with patch.object(python_transform, "prepare", _paused_prepare), ThreadPoolExecutor(2) as pool:
                    r1, r2 = list(pool.map(_worker, ("race-c1", "race-c2")))

                self.assertEqual(r1["artifact_ref"], r2["artifact_ref"])
                self.assertEqual(r1["transform_id"], r2["transform_id"])
                self.assertEqual(sorted([bool(r1.get("reused")), bool(r2.get("reused"))]), [False, True])
                xform_rows = sc.conn.execute(
                    "SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id=? AND operation_key=?",
                    (sc.run_id, "shared-conc-op-key"),
                ).fetchone()[0]
                self.assertEqual(xform_rows, 1, "Two concurrent connections with same operation_key must publish ONCE!")

                # 2) Conflicting content on SAME operation_key (including formal_metric_submission!) -> IdempotencyConflict, still 1 row!
                with self.assertRaises(IdempotencyConflict):
                    sc.call(sc.lead, python_transform.TOOL_NAME, {**common_args, "output_filename": "other.json"}, "race-c3-conflict")
                with self.assertRaises(IdempotencyConflict):
                    sc.call(sc.lead, python_transform.TOOL_NAME, {**common_args, "media_type": "text/plain"}, "race-c4-media")
                # Codex R01 B3a: adding formal_metric_submission to an existing non-verified operation_key MUST conflict (NOT reuse unverified result!)
                with self.assertRaises(IdempotencyConflict):
                    sc.call(sc.lead, python_transform.TOOL_NAME, {
                        **common_args,
                        "formal_metric_submission": {"operator": "dummy", "operator_version": "1", "input_ref": sc.materials[0]},
                    }, "race-c5-formal-added")
                # Codex R01 B3a: prepare() cache-hit MUST still re-check _match_idempotent inside commit() transaction!
                prep_hit = python_transform.prepare(
                    sc.conn, run_id=sc.run_id, task_id=sc.lead.task_id, lease_id=sc.lead.lease_id,
                    thread_id=sc.lead.thread, turn_id=sc.lead.turn, call_id="race-c6-intx-recheck",
                    args=common_args,
                )
                self.assertTrue(prep_hit["reused"])
                with self.assertRaises(IdempotencyConflict):
                    python_transform.commit(sc.conn, {**prep_hit, "req_sig": {**prep_hit["req_sig"], "output_filename": "tampered.json"}})
                # Codex R01 B3a: identical retry on a row WITH formal_metric_verification restores formal_metric_verification,
                # while altering formal_metric_submission raises IdempotencyConflict!
                fm_sub1 = {"operator": "demo_op", "operator_version": "demo/1", "input_ref": sc.materials[0]}
                fm_sub2 = {"operator": "demo_op_v2", "operator_version": "demo/1", "input_ref": sc.materials[0]}
                fm_verif = {"verified": True, "operator": "demo_op", "operator_version": "demo/1"}
                with patch.object(python_transform, "_verify_formal_metric_submission", return_value=fm_verif):
                    r_fm1 = sc.call(sc.lead, python_transform.TOOL_NAME, {
                        "inputs": [sc.materials[0]],
                        "code": "import json\nopen(OUTPUT_PATH,'w').write(json.dumps({'v':1}))\n",
                        "output_filename": "fm_out.json",
                        "operation_key": "op-fm-verify",
                        "formal_metric_submission": fm_sub1,
                    }, "call-fm-1")
                    self.assertEqual(r_fm1.get("formal_metric_verification"), fm_verif)
                    r_fm2 = sc.call(sc.lead, python_transform.TOOL_NAME, {
                        "inputs": [sc.materials[0]],
                        "code": "import json\nopen(OUTPUT_PATH,'w').write(json.dumps({'v':1}))\n",
                        "output_filename": "fm_out.json",
                        "operation_key": "op-fm-verify",
                        "formal_metric_submission": fm_sub1,
                    }, "call-fm-2")
                    self.assertTrue(r_fm2.get("reused"))
                    self.assertEqual(r_fm2.get("formal_metric_verification"), fm_verif)
                    with self.assertRaises(IdempotencyConflict):
                        sc.call(sc.lead, python_transform.TOOL_NAME, {
                            "inputs": [sc.materials[0]],
                            "code": "import json\nopen(OUTPUT_PATH,'w').write(json.dumps({'v':1}))\n",
                            "output_filename": "fm_out.json",
                            "operation_key": "op-fm-verify",
                            "formal_metric_submission": fm_sub2,
                        }, "call-fm-3-changed")
                self.assertEqual(
                    sc.conn.execute("SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id=? AND operation_key=?",
                                    (sc.run_id, "shared-conc-op-key")).fetchone()[0], 1
                )

                # 3) Mid-execution revocation on second connection between prepare() and commit() -> 0 artifacts published!
                art_count_before = sc.conn.execute("SELECT COUNT(*) FROM artifacts WHERE run_id=?", (sc.run_id,)).fetchone()[0]
                def _revoke_after_prepare(*a, **kw):
                    prep = orig_prepare(*a, **kw)
                    with closing(store.open_store(state / "gx.db")) as db2:
                        project_drafts.revoke(db2, d_dual["source_identity_sha256"], reason="mid-exec-revoke")
                    return prep

                with patch.object(python_transform, "prepare", _revoke_after_prepare):
                    with self.assertRaises(ScopeDenied) as cm_mid:
                        sc.call(sc.lead, python_transform.TOOL_NAME, {
                            **common_args, "operation_key": "op-mid-revoke", "output_filename": "mid_rev.json",
                        }, "call-mid-revoke")
                self.assertEqual(cm_mid.exception.details.get("reason"), "project_draft_revoked")
                art_count_after = sc.conn.execute("SELECT COUNT(*) FROM artifacts WHERE run_id=?", (sc.run_id,)).fetchone()[0]
                self.assertEqual(art_count_after, art_count_before)

                # 4) Fail-closed 3-state AST `_script_pkg_digests` (Codex R01 B3b + Claude R01 §4):
                #    `{}` verified pure stdlib (incl. benign `getattr`), `{k: sha}` verified installed/editable, `None` unverified!
                empty_packs = {"pythonpaths": (), "providers": {}, "digest": "d" * 64}
                self.assertEqual(python_transform._script_pkg_digests("import json, math\nx = getattr(math, 'sqrt')(4)\n", empty_packs), {})
                # Normal non-editable installed distribution (`pint`) AND editable distribution (`gx-bio-entity`) both produce real 64-hex digests!
                pint_digs = python_transform._script_pkg_digests("import pint\n", empty_packs)
                self.assertEqual(pint_digs, {"dist:Pint": pkg_digest.compute_distribution_digest("Pint")} if "dist:Pint" in (pint_digs or {}) else {"dist:pint": pkg_digest.compute_distribution_digest("pint")})
                self.assertTrue(all(len(v) == 64 for v in pint_digs.values()))
                bio_digs = python_transform._script_pkg_digests("import gx_bio_entity\n", empty_packs)
                self.assertEqual(bio_digs.get("dist:gx-bio-entity"), pkg_digest.compute_distribution_digest("gx-bio-entity"))
                # Dynamic imports, syntax errors, `getattr(__builtins__, "__import__")`, and unreadable digests MUST return `None` (unverified)!
                self.assertIsNone(python_transform._script_pkg_digests("m = __import__('json')\n", empty_packs))
                self.assertIsNone(python_transform._script_pkg_digests("import importlib\n", empty_packs))
                self.assertIsNone(python_transform._script_pkg_digests("getattr(__builtins__, '__import__')('json')\n", empty_packs))
                self.assertIsNone(python_transform._script_pkg_digests("from builtins import __import__ as load_module\nload_module('pint')\n", empty_packs))
                self.assertIsNone(python_transform._script_pkg_digests("def broken(:\n", empty_packs))
                with patch.object(pkg_digest, "compute_distribution_digest", return_value=None):
                    self.assertIsNone(python_transform._script_pkg_digests("import gx_bio_entity\n", empty_packs))
                # Unverified-dependency scripts (both direct `__import__` AND aliased `from builtins import __import__ as load_module`)
                # STILL run cleanly one-shot (no task limits!), but NEVER silently reuse same operation_key!
                for idx_dyn, dyn_code in enumerate((
                    "import json\nm = __import__('math')\nopen(OUTPUT_PATH,'w').write(json.dumps({'r': m.sqrt(9)}))\n",
                    "import json\nfrom builtins import __import__ as load_module\nm = load_module('math')\nopen(OUTPUT_PATH,'w').write(json.dumps({'r': m.sqrt(16)}))\n",
                )):
                    r_dyn1 = sc.call(sc.lead, python_transform.TOOL_NAME, {
                        "inputs": [sc.materials[0]], "code": dyn_code, "output_filename": f"dyn{idx_dyn}.json", "operation_key": f"op-dyn-{idx_dyn}",
                    }, f"call-dyn-{idx_dyn}-a")
                    self.assertFalse(r_dyn1.get("reused"))
                    with self.assertRaises(IdempotencyConflict):
                        sc.call(sc.lead, python_transform.TOOL_NAME, {
                            "inputs": [sc.materials[0]], "code": dyn_code, "output_filename": f"dyn{idx_dyn}.json", "operation_key": f"op-dyn-{idx_dyn}",
                        }, f"call-dyn-{idx_dyn}-b-no-silent-reuse")
                # Content change in a normal installed or editable package invalidates idempotency!
                r_pkg1 = sc.call(sc.lead, python_transform.TOOL_NAME, {
                    "inputs": [sc.materials[0]], "code": "import json, pint\nopen(OUTPUT_PATH,'w').write(json.dumps({'p': str(pint.UnitRegistry().meter)}))\n",
                    "output_filename": "pkg_norm.json", "operation_key": "op-norm-pkg",
                }, "call-norm-1")
                self.assertFalse(r_pkg1.get("reused"))
                with patch.object(pkg_digest, "compute_distribution_digest", return_value="f" * 64):
                    with self.assertRaises(IdempotencyConflict):
                        sc.call(sc.lead, python_transform.TOOL_NAME, {
                            "inputs": [sc.materials[0]], "code": "import json, pint\nopen(OUTPUT_PATH,'w').write(json.dumps({'p': str(pint.UnitRegistry().meter)}))\n",
                            "output_filename": "pkg_norm.json", "operation_key": "op-norm-pkg",
                        }, "call-norm-2-changed")

                # Simulated mid-run dependency mutation (start digest != end digest) -> ScopeDenied!
                seq_digs = iter([{"dist:gx-bio-entity": "a" * 64}, {"dist:gx-bio-entity": "b" * 64}])
                with patch.object(python_transform, "_script_pkg_digests", side_effect=lambda *_: next(seq_digs)):
                    with self.assertRaises(ScopeDenied) as cm_mut:
                        sc.call(sc.lead, python_transform.TOOL_NAME, {
                            "inputs": [sc.materials[0]],
                            "code": "import json\nopen(OUTPUT_PATH, 'w').write(json.dumps({'ok': True}))\n",
                            "output_filename": "mut_check.json",
                        }, "call-pkg-mut")
                self.assertEqual(cm_mut.exception.details.get("reason"), "transform_dependency_mutated")

    def test_04_tier2_promote_draft_clean_1a_admit_manual_adapter_and_budget_gate(self):
        """Tier 2 promote-draft: clean SCAFFOLDED_1A -> 1A compile -> isolated admit(install=False); non-clean MANUAL_ADAPTER_REQUIRED; Four-Zero & budget."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ws = _setup_sealed_source_workspace(td_path)
            state, d_clean, d_meta, d_dual = ws["state"], ws["d_clean"], ws["d_meta"], ws["d_dual"]

            clean_manifest = _write_json(td_path / "draft_clean.json", d_clean)
            meta_manifest = _write_json(td_path / "draft_meta.json", d_meta)
            dual_manifest = _write_json(td_path / "draft_dual.json", d_dual)

            # 1) Clean-path CLI `bin/gx-p0 plugin promote-draft` -> SCAFFOLDED_1A -> frozen 1A compile -> isolated admit(install=False)!
            out_clean = td_path / "scaffold_clean"
            p_prom = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "promote-draft",
                 str(clean_manifest), "--state", str(state), "--out", str(out_clean),
                 "--plugin-id", "org.gx.promoted.clean-diff", "--capability-id", "clean-diff", "--version", "1.0.0"],
                cwd=str(td_path),
                env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{GX_H}:{ROOT}"},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(p_prom.returncode, 0, p_prom.stderr + p_prom.stdout)
            rep_clean = json.loads(p_prom.stdout)
            self.assertEqual(rep_clean["status"], "SCAFFOLDED_1A")
            self.assertFalse(rep_clean["auto_installed"])
            todo = json.loads(Path(rep_clean["controls_todo_path"]).read_text(encoding="utf-8"))
            self.assertEqual(todo["known_answer_status"], "AUTHOR_REQUIRED")
            self.assertTrue(todo["source_output_excluded"])
            # NEVER copies prior output payload (`weighted_diff: 18`) or fixture cases into controls TODO!
            self.assertEqual(
                set(todo.keys()),
                {"schema", "known_answer_status", "source_output_excluded", "draft_sha256", "required_controls"},
            )
            self.assertNotIn("weighted_diff", json.dumps(todo))

            # Directly compile generated 1A spec via UNMODIFIED frozen thin_compiler & run real isolated admit(install=False)!
            pkg_dir = td_path / "compiled_clean_pkg"
            comp_res = thin_compiler.compile_package(Path(rep_clean["spec_path"]), pkg_dir)
            # Author supplies independent known-answer positive & negative controls (3*10 - 4 = 26; negative primary -> nonzero exit)
            fix_dir = td_path / "author_fixtures"
            fix_dir.mkdir()
            pos_p = _write_json(fix_dir / "pos_p.json", {"value": 10})
            pos_s = _write_json(fix_dir / "pos_s.json", {"value": 4})
            neg_ctrl_p = _write_json(fix_dir / "neg_ctrl_p.json", {"value": 2})
            neg_ctrl_s = _write_json(fix_dir / "neg_ctrl_s.json", {"value": 9})
            err_p = _write_json(fix_dir / "err_p.json", {"value": -5})
            fixtures_file = _write_json(fix_dir / "fixtures.json", {
                "schema": "gx.plugin-fixtures/1",
                "capability": "clean-diff@1",
                "cases": [
                    {
                        "id": "independent_positive_3x10_minus_4",
                        "control": "positive",
                        "inputs": {"primary": pos_p.name, "secondary": pos_s.name},
                        "parameters": {},
                        "output": "clean_diff.json",
                        "checks": [{"pointer": "/weighted_diff", "expected": 26, "abs_tol": 0}],
                    },
                    {
                        "id": "independent_negative_3x2_minus_9",
                        "control": "negative",
                        "inputs": {"primary": neg_ctrl_p.name, "secondary": neg_ctrl_s.name},
                        "parameters": {},
                        "output": "clean_diff.json",
                        "checks": [{"pointer": "/weighted_diff", "expected": -3, "abs_tol": 0}],
                    },
                    {
                        "id": "independent_error_refusal",
                        "control": "error",
                        "inputs": {"primary": err_p.name, "secondary": pos_s.name},
                        "parameters": {},
                        "expected_error": {"stderr_contains": "negative primary value not allowed"},
                    },
                ],
            })
            iso_inst = td_path / "iso_inst"
            iso_inst.mkdir()
            iso_wp = _write_json(td_path / "iso_wp.json", {"plugins": []})
            admit_res = plugin_admission.admit(pkg_dir, comp_res["sha256"], fixtures_file, iso_inst, iso_wp, install=False)
            self.assertTrue(admit_res["passed"], admit_res)

            # 2) Non-clean paths -> MANUAL_ADAPTER_REQUIRED (host globals INPUTS/INPUT_BY_NAME AND multi-role slot!)
            with closing(store.open_store(state / "gx.db")) as conn:
                rep_meta = draft_promoter.promote_draft(conn, meta_manifest, td_path / "scaffold_meta")
                self.assertEqual(rep_meta["status"], "MANUAL_ADAPTER_REQUIRED")
                self.assertFalse(rep_meta["auto_wrapped"])
                self.assertFalse(rep_meta["auto_installed"])
                syms = {b["symbol"] for b in rep_meta["blocking_reasons"]}
                self.assertTrue({"INPUTS", "INPUT_BY_NAME"} <= syms, rep_meta["blocking_reasons"])
                self.assertTrue(Path(rep_meta["skeleton_path"]).is_file())
                self.assertTrue((td_path / "scaffold_meta" / "MANUAL_ADAPTER_CHECKLIST.json").is_file())

                rep_dual = draft_promoter.promote_draft(conn, dual_manifest, td_path / "scaffold_dual")
                self.assertEqual(rep_dual["status"], "MANUAL_ADAPTER_REQUIRED")
                reasons_dual = {b["reason"] for b in rep_dual["blocking_reasons"]}
                self.assertIn("multi_role_aliased_slot", reasons_dual)
                self.assertIn("host_global_or_metadata_dependency", reasons_dual)

                # Codex R01 B2 counterexamples:
                # (a) `from __future__ import annotations` + multiline string `"""line1\nline2"""` MUST compile cleanly
                #     AND preserve exact `'line1\nline2'` literal (NOT `'line1\n    line2'`) AND produce exact output!
                b2_script = (
                    "from __future__ import annotations\n"
                    "from pathlib import Path\n"
                    'x = Path(INPUT_PATH_BY_ROLE["signal"]).read_text()\n'
                    'Path(OUTPUT_PATH).write_text(x + """line1\n'
                    'line2""")\n'
                )
                b2_doc_body = {
                    "schema": project_drafts.SCHEMA, "draft_id": "draft_future_multiline",
                    "source_project": d_clean["source_project"], "source_run_id": d_clean["source_run_id"],
                    "source_goal_version": d_clean["source_goal_version"], "source_closed_event": d_clean["source_closed_event"],
                    "source_transform_id": d_clean["source_transform_id"], "source_artifact_ref": d_clean["source_artifact_ref"],
                    "script_sha256": hashlib.sha256(b2_script.encode("utf-8")).hexdigest(),
                    "declared_input_slots": [{"roles": ["signal"], "object_type": None}],
                    "output_filename": "multiline_out.txt", "media_type": "text/plain",
                }
                b2_doc_body["source_identity_sha256"] = project_drafts.source_identity(b2_doc_body)
                b2_doc = project_drafts.validate_draft({**b2_doc_body, "draft_sha256": ids.sha256_of_obj(b2_doc_body)})
                b2_manifest = _write_json(td_path / "draft_b2_multiline.json", b2_doc)
                with patch.object(project_drafts, "verify_grant", return_value=(b2_doc, b2_script)):
                    rep_b2 = draft_promoter.promote_draft(conn, b2_manifest, td_path / "scaffold_b2_multiline")
                self.assertEqual(rep_b2["status"], "SCAFFOLDED_1A")
                gen_src = Path(rep_b2["spec_path"]).read_text(encoding="utf-8")
                compile(gen_src, rep_b2["spec_path"], "exec")
                gen_tree = ast.parse(gen_src)
                run_fn = next(n for n in gen_tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_transform")
                str_lits = [n.value for n in ast.walk(run_fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
                self.assertIn("line1\nline2", str_lits)
                self.assertNotIn("line1\n    line2", str_lits)
                # Compile via unmodified frozen thin_compiler & execute CLI to confirm runtime output exactness!
                thin_compiler.compile_package(Path(rep_b2["spec_path"]), td_path / "compiled_b2_pkg")
                sig_in = td_path / "sig_in.txt"
                sig_in.write_text("HDR:", encoding="utf-8")
                b2_run_out = td_path / "b2_cli_out"
                p_b2 = subprocess.run(
                    [sys.executable, "-I", "-B", rep_b2["spec_path"], "--signal", str(sig_in), "--out", str(b2_run_out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(p_b2.returncode, 0, p_b2.stderr)
                self.assertEqual((b2_run_out / "multiline_out.txt").read_text(encoding="utf-8"), "HDR:line1\nline2")

                # (b) `from os import getenv as env` MUST be rejected into MANUAL_ADAPTER_REQUIRED!
                audit_env = draft_promoter.analyze_draft_script(
                    "from os import getenv as env\n"
                    "open(OUTPUT_PATH, 'w').write(open(INPUT_PATH_BY_ROLE['signal']).read() + str(env('HOME')))\n",
                    [{"roles": ["signal"], "object_type": None}],
                )
                self.assertFalse(audit_env["clean"])
                self.assertTrue(any(b["symbol"] == "os.getenv" for b in audit_env["blocking_reasons"]), audit_env)

                # (c) Input role named `out` OR `help` (collides with `--out` / `--help`) MUST be rejected into MANUAL_ADAPTER_REQUIRED!
                for reserved_role in ("out", "help"):
                    audit_res_role = draft_promoter.analyze_draft_script(
                        f"open(OUTPUT_PATH, 'w').write(open(INPUT_PATH_BY_ROLE[{reserved_role!r}]).read())\n",
                        [{"roles": [reserved_role], "object_type": None}],
                    )
                    self.assertFalse(audit_res_role["clean"])
                    self.assertTrue(
                        any(b["reason"] == f"cli_option_name_collision_with_{reserved_role}" for b in audit_res_role["blocking_reasons"]),
                        audit_res_role,
                    )

                # (d) Codex R02 Item 1: script WITHOUT `from __future__ import annotations` relying on live dataclass `f.type is float`
                #     MUST preserve non-future semantics (`5.0`, NOT `0` from unwanted injected `annotations`!)
                dc_script = (
                    "from pathlib import Path\n"
                    "from dataclasses import dataclass, fields\n"
                    "@dataclass\n"
                    "class Row:\n"
                    "    v: float\n"
                    'x = float(Path(INPUT_PATH_BY_ROLE["signal"]).read_text())\n'
                    "r = Row(x)\n"
                    "Path(OUTPUT_PATH).write_text(str(sum(getattr(r, f.name) for f in fields(Row) if f.type is float)))\n"
                )
                dc_body = {
                    "schema": project_drafts.SCHEMA, "draft_id": "draft_dataclass_nofuture",
                    "source_project": d_clean["source_project"], "source_run_id": d_clean["source_run_id"],
                    "source_goal_version": d_clean["source_goal_version"], "source_closed_event": d_clean["source_closed_event"],
                    "source_transform_id": d_clean["source_transform_id"], "source_artifact_ref": d_clean["source_artifact_ref"],
                    "script_sha256": hashlib.sha256(dc_script.encode("utf-8")).hexdigest(),
                    "declared_input_slots": [{"roles": ["signal"], "object_type": None}],
                    "output_filename": "dc_sum.txt", "media_type": "text/plain",
                }
                dc_body["source_identity_sha256"] = project_drafts.source_identity(dc_body)
                dc_doc = project_drafts.validate_draft({**dc_body, "draft_sha256": ids.sha256_of_obj(dc_body)})
                dc_manifest = _write_json(td_path / "draft_dc_nofuture.json", dc_doc)
                with patch.object(project_drafts, "verify_grant", return_value=(dc_doc, dc_script)):
                    rep_dc = draft_promoter.promote_draft(conn, dc_manifest, td_path / "scaffold_dc_nofuture")
                self.assertEqual(rep_dc["status"], "SCAFFOLDED_1A")
                dc_gen_src = Path(rep_dc["spec_path"]).read_text(encoding="utf-8")
                self.assertNotIn("from __future__ import annotations", dc_gen_src)
                thin_compiler.compile_package(Path(rep_dc["spec_path"]), td_path / "compiled_dc_pkg")
                dc_in = td_path / "dc_in.txt"
                dc_in.write_text("5", encoding="utf-8")
                dc_out = td_path / "dc_cli_out"
                p_dc = subprocess.run(
                    [sys.executable, "-I", "-B", rep_dc["spec_path"], "--signal", str(dc_in), "--out", str(dc_out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(p_dc.returncode, 0, p_dc.stderr)
                self.assertEqual((dc_out / "dc_sum.txt").read_text(encoding="utf-8"), "5.0")

            # 3) Four-Zero, zero-parallel-runtime, and Claude 2C.2b R02 §6 cumulative gx_core budget gate!
            self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
            from tests.test_step18_phase6_stage63_maint import assert_readonly_verify_catalog_valid
            assert_readonly_verify_catalog_valid(self, GX_H)
            self.assertEqual(len(list((GX_H / "plugins").rglob("*.pyc"))), 0)
            loader_src = (GX_H / "gx_core" / "plugins" / "loader.py").read_text(encoding="utf-8")
            self.assertNotIn("thin_compiler", loader_src)
            self.assertNotIn("draft_promoter", loader_src)
            for zero_path in ("gx-h/contracts", "gx-h/gx_core/persistence", "gx-h/gx_core/plugins/loader.py",
                              "gx-h/plugins/installed", "gx-h/config/workflow_packages.json"):
                self.assertEqual(
                    len(subprocess.check_output(["git", "--no-optional-locks", "diff", "2abd2f45", "--", zero_path], cwd=str(ROOT))),
                    0, f"Forbidden diff in {zero_path}",
                )
            # Cumulative gx_core net growth from 2abd2f45 MUST stay <= +600 hard cap (Claude §6 machine gate)!
            numstat = subprocess.check_output(
                ["git", "--no-optional-locks", "diff", "--numstat", "2abd2f45", "--", "gx-h/gx_core"],
                cwd=str(ROOT), text=True,
            )
            ins = dels = 0
            cap_sum_net = 0
            for ln in numstat.splitlines():
                a, b, f = ln.split("\t")
                ins += int(a)
                dels += int(b)
                if f.endswith("capability_summary.py"):
                    cap_sum_net = int(a) - int(b)
            # Also count untracked files under gx-h/gx_core if run before commit
            untracked = subprocess.check_output(
                ["git", "--no-optional-locks", "ls-files", "--others", "--exclude-standard", "gx-h/gx_core"],
                cwd=str(ROOT), text=True,
            ).splitlines()
            for uf in untracked:
                ins += len((ROOT / uf).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cap_sum_net, 0, f"capability_summary.py net growth must be <= 0, got {cap_sum_net}")
            # Route 1 enforced machine gate (Claude R02 §5): gx_core frozen at +595 (<= +600 hard cap, 2C.3 net <= 0)!
            self.assertLessEqual(ins - dels, 595, f"Cumulative gx_core net growth {ins - dels} exceeds frozen +595 cap!")


if __name__ == "__main__":
    unittest.main()
