"""Step 12: Task-level causal input scope unification, retraction enforcement, and dual-funnel AST guard.

Covers every converged acceptance requirement from GXStep12_RecipeScope_Design_R01..R04:
  1. Live Step 12 gx_core budget gate (a0a7f853.. <= +120 net), frozen-path 0 B, legacy defaults, 0 .pyc,
     and bidirectional fail-closed AST guard over BOTH funnels (scope_refs + visible_refs) with negative self-tests.
  2. Native callback E2E: same-task gx_python_transform -> (NO gx_read_artifact) -> gx_instantiate_recipe ->
     gx_decide_revision -> job SETTLED, compared byte-for-byte against independent manual add_node; chained
     same-task transforms; unchanged SAVE / wrong-slot / schema-mismatch rejections.
  3. Mid-turn in-place lease_reissued (new lease succeeds, old lease refused), delegated native_subagent
     same-task transform, and Study 1 cross-task counterexample (pub_ev > cursor, absent from visible_refs_json
     and binding_extra_refs).
  4. Post-cursor module transform laundering blocked across ALL 4 Lead gates (gx_python_transform,
     gx_instantiate_recipe, gx_decide_revision, gx_reply_module) then allowed after Lead brief refresh;
     module-side _allowed_input_refs operation_receipts counterexample (Codex R02 §1).
  5. Retraction enforcement (direct & 2-hop indirect SOURCE_RETRACTED), zero-parent pure computation (inputs=[]
     allowed for computation, refused by formal derived_handoff.require_origins), unrelated retraction isolation,
     genuine two-transaction prepare -> commit TOCTOU (v6_decisions + python_transform normal & operation_key),
     plus unchanged holdout & macro handoff gates (ad_hoc@1 immediate_refs & non-ad_hoc@1 frozen visible_refs).
  6. v6_jobs._run_node deferred runtime binding & parked-request resumption after retraction (Codex R02 §2),
     plus evidence_gate.source_ref retraction BEFORE v62_evidence.require_ready on BOTH condition-true &
     condition-false branches (Codex R03).
"""
from __future__ import annotations

import ast
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GX_H_ROOT = _REPO_ROOT / "gx-h"
for _p in (str(_REPO_ROOT), str(_GX_H_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import registry, shipped
from gx_core.context import Ctx, Principal
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    capability_views,
    derived_handoff,
    harness_policy,
    module_guidance,
    python_transform,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_native,
    v6_recipes,
    v62_evidence,
    v62_modules,
    v62_native,
    v62_sources,
)
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins

REPO = _REPO_ROOT
GX_H = _GX_H_ROOT
STEP12_BASE_COMMIT = "a0a7f853b199382ce155f827d01dc5f4bf689fb5"
STEP12_FINAL_COMMIT = "07925a31a2ab3295d0f97c46914b80e04634d3ad"
STEP12_GX_CORE_NET_BUDGET = 120
EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
METER_CAP = "meter-telemetry-ingest@1"

ZERO_DIFF_PATHS = (
    "gx-h/contracts",
    "gx-h/gx_core/persistence",
    "gx-h/gx_core/plugins/loader.py",
    "gx-h/gx_core/plugins/catalog.py",
    "gx-h/gx_core/p0/v6_method_context.py",
    "gx-h/plugins/installed/org.gx.archival-molecule-qc/1.0.0",
    "gx-h/plugins/installed/org.gx.record-method-builder/1.0.0",
)

# Exact reviewed dual-funnel allowlists keyed by (relpath, enclosing_func, callee, target_arg) -> count.
# Any new or altered call site anywhere under gx-h/gx_core/ fails closed.
EXPECTED_UNBOUNDED_ALLOWLIST: Counter[tuple[str, str, str, str]] = Counter({
    # claim_feedback: gated downstream by derived_handoff.require_origins + immediate_refs + leaves <= visible
    ("gx_core/p0/claim_feedback.py", "require_references", "python_transform.scope_refs", "run"): 1,
    # module_guidance: same-seat caller (request_guidance) & private_originals-only cross-seat check (reply_module)
    ("gx_core/p0/module_guidance.py", "request_guidance", "v62_modules.visible_refs", "module"): 1,
    ("gx_core/p0/module_guidance.py", "reply_module", "v62_modules.visible_refs", "module"): 1,
    # research_handoff: same-seat member/actor & intersection-only non-granting recipient check
    ("gx_core/p0/research_handoff.py", "inbox", "research_topics.visible_refs", "member"): 1,
    ("gx_core/p0/research_handoff.py", "send", "v62_modules.visible_refs", "actor"): 1,
    ("gx_core/p0/research_handoff.py", "send", "v62_modules.visible_refs", "recipient"): 1,
    # research_topics: thin wrapper + same-seat member checks + backend non-granting wake/notice checks
    ("gx_core/p0/research_topics.py", "visible_refs", "v62_modules.visible_refs", "member"): 1,
    ("gx_core/p0/research_topics.py", "context", "visible_refs", "member"): 1,
    ("gx_core/p0/research_topics.py", "check_receipt", "visible_refs", "member"): 2,
    ("gx_core/p0/research_topics.py", "pending", "visible_refs", "member"): 1,
    ("gx_core/p0/research_topics.py", "_wake", "visible_refs", "peer"): 1,
    ("gx_core/p0/research_topics.py", "notice_due", "visible_refs", "peer"): 1,
    ("gx_core/p0/research_topics.py", "send", "visible_refs", "member"): 1,
    # v62_modules: same-seat recovery_context & L1 parent_mod -> L2 delegation (check_transforms / require_origins gated)
    ("gx_core/p0/v62_modules.py", "recovery_context", "visible_refs", "module"): 1,
    ("gx_core/p0/v62_modules.py", "prepare_open", "visible_refs", "parent_mod"): 1,
    # v62_native: same-seat read-only authorize_read gate (with recipe_holdout check)
    ("gx_core/p0/v62_native.py", "authorize_read", "v62_modules.visible_refs", "instance"): 1,
})

EXPECTED_NULLABLE_PASSTHROUGH: Counter[tuple[str, str, str, str]] = Counter({
    ("gx_core/p0/v62_modules.py", "visible_refs", "python_transform.scope_refs", "row['run_id']"): 1,
})

EXPECTED_BOUNDED_CALLS: Counter[tuple[str, str, str, str]] = Counter({
    ("gx_core/p0/v6_goal.py", "_brief", "python_transform.scope_refs", "rid"): 1,
    ("gx_core/p0/v62_modules.py", "_brief", "visible_refs", "row"): 1,
    ("gx_core/p0/python_transform.py", "_allowed_input_refs", "v62_modules.visible_refs", "module"): 1,
})


def _scan_funnel_calls(sources: list[tuple[str, str]]) -> tuple[Counter, Counter, Counter]:
    """AST-scan Python sources for ALL scope_refs(...) and visible_refs(...) calls."""
    unbounded: Counter[tuple[str, str, str, str]] = Counter()
    passthrough: Counter[tuple[str, str, str, str]] = Counter()
    bounded: Counter[tuple[str, str, str, str]] = Counter()

    for rel, src in sources:
        tree = ast.parse(src, filename=rel)

        class _Visitor(ast.NodeVisitor):
            def __init__(self):
                self.fn_stack: list[tuple[str, set[str]]] = []

            def _visit_fn(self, node):
                nullable_params: set[str] = set()
                args = node.args
                pos_args = list(args.posonlyargs) + list(args.args)
                for a, d in zip(pos_args[len(pos_args) - len(args.defaults):], args.defaults):
                    if isinstance(d, ast.Constant) and d.value is None:
                        nullable_params.add(a.arg)
                for a, d in zip(args.kwonlyargs, args.kw_defaults):
                    if isinstance(d, ast.Constant) and d.value is None:
                        nullable_params.add(a.arg)
                self.fn_stack.append((node.name, nullable_params))
                self.generic_visit(node)
                self.fn_stack.pop()

            visit_FunctionDef = _visit_fn
            visit_AsyncFunctionDef = _visit_fn

            def visit_Call(self, node):
                callee = None
                if isinstance(node.func, ast.Name) and node.func.id in ("scope_refs", "visible_refs"):
                    callee = node.func.id
                elif isinstance(node.func, ast.Attribute) and node.func.attr in ("scope_refs", "visible_refs"):
                    callee = f"{ast.unparse(node.func.value)}.{node.func.attr}"
                if callee is not None:
                    enclosing = ".".join(name for name, _ in self.fn_stack) or "<module>"
                    nullable_here = self.fn_stack[-1][1] if self.fn_stack else set()
                    target_arg = (
                        ast.unparse(node.args[1]) if len(node.args) >= 2
                        else (ast.unparse(node.args[0]) if len(node.args) == 1 else "")
                    )
                    key = (rel, enclosing, callee, target_arg)
                    te_kw = next((kw for kw in node.keywords if kw.arg == "through_event"), None)
                    if te_kw is None or (isinstance(te_kw.value, ast.Constant) and te_kw.value.value is None):
                        unbounded[key] += 1
                    elif isinstance(te_kw.value, ast.Name) and te_kw.value.id in nullable_here:
                        passthrough[key] += 1
                    else:
                        bounded[key] += 1
                self.generic_visit(node)

        _Visitor().visit(tree)
    return unbounded, passthrough, bounded


def _write_telemetry(path: Path, *, site_id: str = "S1", m1: float = 10.0, schema_id: str | None = None) -> Path:
    doc = {
        "site_id": site_id,
        "intervals": [
            {"ts": "2026-12-17T00:00:00Z", "main_kwh": m1, "submeters": {"a": m1 * 0.6, "b": m1 * 0.4}},
            {"ts": "2026-12-17T01:00:00Z", "main_kwh": m1 + 2.0, "submeters": {"a": (m1 + 2.0) * 0.6, "b": (m1 + 2.0) * 0.4}},
        ],
        "reported_loss_kwh": 0.0,
    }
    if schema_id is not None:
        doc["schema"] = schema_id
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _make_branch(alias: str = "b1", *, budget_jobs: int = 2) -> dict:
    return {
        "op": "open_branch",
        "branch": f"local:{alias}",
        "hypothesis": f"Evaluate {alias}",
        "alternative": "No measurable discrepancy",
        "discriminating_observation": "Audit summary values",
        "budget_limits": {"job_submissions": budget_jobs, "cpu_seconds": 240},
    }


def _retract_source_artifact(conn, run_id: str, artifact_ref: str) -> str:
    """Register (if absent) and retract a source artifact in a dedicated transaction."""
    art = conn.execute(
        "SELECT sha256, bytes, media_type FROM artifacts WHERE run_id=? AND artifact_ref=?",
        (run_id, artifact_ref),
    ).fetchone()
    assert art is not None, f"Missing artifact {artifact_ref}"
    with store.transaction(conn, transaction_owner="Test", operation="retract_source", run_id=run_id):
        row = conn.execute(
            "SELECT source_id FROM sources WHERE namespace=? AND blob_artifact_ref=?",
            (run_id, artifact_ref),
        ).fetchone()
        if row is None:
            sid = "gxs_" + ids.sha256_of_obj([run_id, artifact_ref])[:32]
            now = clock.now_iso()
            conn.execute(
                """INSERT INTO sources(
                    source_id, namespace, status, kind, title, blob_artifact_ref, blob_sha256,
                    bytes, media_type, text_coverage, segments_count, retraction_status,
                    sha256, origin, provenance_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sid, run_id, "PARSED", "dataset", artifact_ref, artifact_ref, art["sha256"],
                    art["bytes"], art["media_type"] or "application/json", "FULL", 1, None,
                    art["sha256"], "INGEST", "{}", now, now,
                ),
            )
        else:
            sid = row[0]
        store.append_event(
            conn,
            run_id=run_id,
            kind="source.transition",
            subject_kind="source",
            subject_id=sid,
            new_state="RETRACTED",
            actor="source-owner",
        )
        conn.execute(
            "UPDATE sources SET status='RETRACTED', retraction_status='RETRACTED' WHERE source_id=?",
            (sid,),
        )
    return sid


def _transform_telemetry_code(scale: float = 1.0, site_suffix: str = "") -> str:
    return (
        "import json; from pathlib import Path\n"
        "doc = json.loads(Path(INPUTS[0]['path']).read_text(encoding='utf-8'))\n"
        f"doc['site_id'] = str(doc['site_id']) + {site_suffix!r}\n"
        "for row in doc['intervals']:\n"
        f"    row['main_kwh'] = round(float(row['main_kwh']) * {scale!r}, 6)\n"
        f"    row['submeters'] = {{k: round(float(v) * {scale!r}, 6) for k, v in row['submeters'].items()}}\n"
        "Path(OUTPUT_PATH).write_text(json.dumps(doc), encoding='utf-8')\n"
    )


def _identity_for(study: ResearchStudy, actor, call_id: str) -> dict:
    row = study.roots._binding(actor.thread)
    return {
        "run_id": study.run_id,
        "task_id": row["task_id"],
        "lease_id": row["lease_id"],
        "thread_id": actor.thread,
        "turn_id": actor.turn,
        "call_id": call_id,
    }


def _start_second_run_same_db(study_dir: Path, project: str, run_key: str, input_files: list[dict]) -> str:
    run_budget = {
        "job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
        "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
    }
    workspace_budget = {k: (v * 4 if v else 0) for k, v in run_budget.items()}
    spec = {
        "mode": "goal",
        "project": project,
        "research_effort": "medium",
        "objective": f"Target study {run_key}",
        "capabilities": [METER_CAP],
        "input_files": input_files,
        "discovery_policy": capability_views.DISCOVERY_POLICY,
        "harness_policy": harness_policy.VERSION,
        "workspace": {"objective_scope": "run"},
        "run_budget": run_budget,
        "workspace_budget": workspace_budget,
        "turn_token_budget": 1000,
    }
    from gx_core.native_release import native_state

    state = study_dir / "state"
    with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
        return v6_goal.start(conn, spec, run_key=run_key, current=None)["run_id"]


def _settle_single_node(conn, run_id: str, node_id: str) -> dict:
    """Run and settle ONLY ``node_id`` without advancing downstream dependent nodes."""
    import time
    from gx_core.jobs.service import JobService

    svc = JobService(conn)
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        node = v6_jobs._node(conn, run_id, node_id)
        if node["status"] in v6_jobs.NODE_TERMINAL:
            return dict(node)
        v6_jobs._run_node(conn, node, svc, None)
        node = v6_jobs._node(conn, run_id, node_id)
        if node["status"] in v6_jobs.NODE_TERMINAL:
            return dict(node)
        time.sleep(0.035)
    raise TimeoutError(f"Single node did not settle: {node_id}")


class _TargetedStudy(ResearchStudy):
    def __init__(self, directory: Path, target_run_id: str):
        super().__init__(directory, reopen=True)
        self._target_run_id = target_run_id

    def __enter__(self):
        import os
        from gx_core.native_release import native_state
        from gx_core.p0.roots import Roots

        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.stack.enter_context(native_state(self.state))
            self.conn = self.stack.enter_context(closing(store.open_store(self.state / "gx.db")))
            self.run_id = self._target_run_id
            info = self.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
            self.materials = [f["artifact_ref"] for f in json.loads(info[0])["files"]]
            self.stack.enter_context(patch("gx_core.p0.roots.tempfile.gettempdir", return_value=str(self.directory)))
            self.roots = Roots(self.conn, run_id=self.run_id, cwd=self.state, token_budget=10)
            self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
            return self
        except BaseException:
            self.stack.close()
            raise


class TestStep12RecipeScopeUnification(unittest.TestCase):
    """Step 12 live budget, fail-closed AST guard, causal scope unification, and retraction enforcement."""

    # ------------------------------------------------------------------ 1
    def test_01_step12_live_budget_invariants_and_fail_closed_ast_guard(self):
        """Live a0a7f853.. gx_core budget <= +120, frozen paths 0 B, legacy defaults, 0 .pyc, & fail-closed AST guard."""
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")
        self.assertEqual(list((GX_H / "plugins").rglob("*.pyc")), [])

        for rel in ZERO_DIFF_PATHS:
            res = subprocess.run(
                ["git", "diff", STEP12_BASE_COMMIT, "--", rel],
                cwd=str(REPO), text=True, capture_output=True, check=True,
            )
            self.assertEqual(res.stdout.strip(), "", f"Unexpected diff vs {STEP12_BASE_COMMIT[:8]} in {rel}:\n{res.stdout}")

        # Historical Step 12 LOC budget is pinned to its closed interval BASE..FINAL (following test_step11);
        # frozen paths above and the AST dual-funnel guard below remain live against HEAD.
        numstat = subprocess.run(
            ["git", "diff", "--numstat", f"{STEP12_BASE_COMMIT}..{STEP12_FINAL_COMMIT}", "--", "gx-h/gx_core"],
            cwd=str(REPO), text=True, capture_output=True, check=True,
        )
        added = deleted = 0
        for line in numstat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        net = added - deleted
        self.assertLessEqual(
            net,
            STEP12_GX_CORE_NET_BUDGET,
            f"Step 12 gx_core net growth +{added}/-{deleted} = {net:+d} exceeds budget <= +{STEP12_GX_CORE_NET_BUDGET}",
        )

        # Bidirectional exact AST guard across ALL .py files in gx-h/gx_core/
        gx_core_root = GX_H / "gx_core"
        sources = [
            (str(p.relative_to(GX_H)), p.read_text(encoding="utf-8"))
            for p in sorted(gx_core_root.rglob("*.py"))
        ]
        unbounded, passthrough, bounded = _scan_funnel_calls(sources)
        self.assertEqual(unbounded, EXPECTED_UNBOUNDED_ALLOWLIST)
        self.assertEqual(passthrough, EXPECTED_NULLABLE_PASSTHROUGH)
        self.assertEqual(bounded, EXPECTED_BOUNDED_CALLS)

        # Negative self-tests proving the AST guard genuinely fails closed
        bad_scope_src = "def leak(conn, rid):\n    return python_transform.scope_refs(conn, rid, 'run')\n"
        u_bad1, _, _ = _scan_funnel_calls([*sources, ("gx_core/p0/synthetic_bad.py", bad_scope_src)])
        self.assertNotEqual(u_bad1, EXPECTED_UNBOUNDED_ALLOWLIST)

        bad_vis_src = "def leak2(conn, other):\n    return v62_modules.visible_refs(conn, other)\n"
        u_bad2, _, _ = _scan_funnel_calls([*sources, ("gx_core/p0/synthetic_bad2.py", bad_vis_src)])
        self.assertNotEqual(u_bad2, EXPECTED_UNBOUNDED_ALLOWLIST)

        bad_explicit_none = "def leak3(conn, rid):\n    return python_transform.scope_refs(conn, rid, 'run', through_event=None)\n"
        u_bad3, _, _ = _scan_funnel_calls([*sources, ("gx_core/p0/synthetic_bad3.py", bad_explicit_none)])
        self.assertNotEqual(u_bad3, EXPECTED_UNBOUNDED_ALLOWLIST)

        # Extra duplicate call inside an already-allowlisted function must also fail closed (count 3 != 2)
        extra_dup = "def check_receipt(conn, member):\n    return visible_refs(conn, member)\n"
        u_bad4, _, _ = _scan_funnel_calls([*sources, ("gx_core/p0/research_topics.py", extra_dup)])
        self.assertEqual(u_bad4[("gx_core/p0/research_topics.py", "check_receipt", "visible_refs", "member")], 3)
        self.assertNotEqual(u_bad4, EXPECTED_UNBOUNDED_ALLOWLIST)

    # ------------------------------------------------------------------ 2
    def test_02_same_task_transform_to_instantiate_decide_settle_vs_manual_and_chains(self):
        """Native E2E: transform -> chained transform -> (no readback) -> instantiate -> decide -> settle == manual."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            work = td_path / "ws"
            f_src = _write_telemetry(td_path / "src_telem.json", site_id="S1", m1=10.0, schema_id="gx.step12.telem/1")
            f_tgt = _write_telemetry(td_path / "tgt_telem.json", site_id="S2", m1=20.0, schema_id="gx.step12.telem/1")
            f_wrong_schema = _write_telemetry(td_path / "wrong_schema.json", site_id="S3", m1=30.0, schema_id="gx.step12.other/1")

            wb = {
                "job_submissions": 80, "worker_tasks": 192, "cpu_seconds": 4800,
                "api_calls": 192, "tokens": 480000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 8,
            }
            with ResearchStudy(
                work,
                spec_updates={
                    "project": "step12-reuse",
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [{"path": str(f_src), "role": "raw_telemetry"}],
                    "workspace_budget": wb,
                },
            ) as s1:
                s1.call(s1.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q1")
                dec1 = s1.call(
                    s1.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run baseline meter audit to save portable recipe.",
                            "evidence_refs": [s1.materials[0]],
                            "ops": [
                                _make_branch("b_src"),
                                {
                                    "op": "add_node",
                                    "branch": "local:b_src",
                                    "node": "local:m1",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s1.materials[0]}],
                                    "parameters": {},
                                    "question": "Audit source telemetry",
                                },
                            ],
                        }
                    },
                    "d1",
                )
                nid1 = dec1["aliases"]["local:m1"]
                self.assertEqual(s1.settle(nid1)["status"], "SUCCEEDED")
                lead2 = s1.next_actor("run")
                saved = s1.call(
                    lead2,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "meter-audit-step12",
                        "version": "1",
                        "title": "Meter telemetry audit",
                        "nodes": [{"slot": "audit", "node_id": nid1}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": s1.materials[0]}],
                        "id_alignment": "site_id",
                        "missing_values": "none",
                        "units": "kWh",
                    },
                    "save-rec",
                )
                # Verify SAVE still rejects same-turn transform (not in frozen visible_refs_json)
                x_s1 = s1.call(
                    lead2,
                    "gx_python_transform",
                    {
                        "inputs": [s1.materials[0]],
                        "code": _transform_telemetry_code(scale=1.0),
                        "output_filename": "s1_same_turn.json",
                    },
                    "xf-s1",
                )["artifact_ref"]
                with self.assertRaises(ScopeDenied):
                    s1.call(
                        lead2,
                        v6_recipes.SAVE,
                        {
                            "recipe_id": "meter-audit-bad-save",
                            "version": "1",
                            "title": "Should fail frozen SAVE check",
                            "nodes": [{"slot": "audit", "node_id": nid1}],
                            "inputs": [{"name": "raw_telemetry", "artifact_ref": x_s1}],
                            "id_alignment": "site_id",
                            "missing_values": "none",
                            "units": "kWh",
                        },
                        "save-bad",
                    )

            rid2 = _start_second_run_same_db(
                work,
                "step12-reuse",
                "run2-target",
                [
                    {"path": str(f_tgt), "role": "raw_telemetry"},
                    {"path": str(f_wrong_schema), "role": "wrong_schema_telemetry"},
                ],
            )
            with _TargetedStudy(work, rid2) as s2:
                lead = s2.next_actor("run")
                s2.call(lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q2")
                # Chained same-task gx_python_transform (NO gx_read_artifact called on either!)
                xf1 = s2.call(
                    lead,
                    "gx_python_transform",
                    {
                        "inputs": [s2.materials[0]],
                        "code": _transform_telemetry_code(scale=1.5, site_suffix="_x1"),
                        "output_filename": "telem_step1.json",
                    },
                    "xf-1",
                )
                xf2 = s2.call(
                    lead,
                    "gx_python_transform",
                    {
                        "inputs": [xf1["artifact_ref"]],
                        "code": _transform_telemetry_code(scale=2.0, site_suffix="_x2"),
                        "output_filename": "telem_step2.json",
                    },
                    "xf-2",
                )
                x2_ref = xf2["artifact_ref"]

                # Unchanged contract rejections: wrong slot name & mismatched JSON schema
                with self.assertRaises(SchemaInvalid) as wrong_slot:
                    s2.call(
                        lead,
                        v6_recipes.INSTANTIATE,
                        {
                            "recipe": saved["reference"],
                            "digest": saved["digest"],
                            "branch": "local:b_badslot",
                            "prefix": "pbad1",
                            "inputs": {"wrong_name": x2_ref},
                        },
                        "inst-wrong-slot",
                    )
                self.assertEqual(wrong_slot.exception.details.get("reason"), "input_contract_mismatch")

                with self.assertRaises(SchemaInvalid) as wrong_schema:
                    s2.call(
                        lead,
                        v6_recipes.INSTANTIATE,
                        {
                            "recipe": saved["reference"],
                            "digest": saved["digest"],
                            "branch": "local:b_badschema",
                            "prefix": "pbad2",
                            "inputs": {"raw_telemetry": s2.materials[1]},
                        },
                        "inst-wrong-schema",
                    )
                self.assertEqual(wrong_schema.exception.details.get("reason"), "input_contract_mismatch")

                # Path A: same-task gx_instantiate_recipe WITHOUT gx_read_artifact -> gx_decide_revision -> SETTLED
                inst = s2.call(
                    lead,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:b_rec",
                        "prefix": "prec",
                        "inputs": {"raw_telemetry": x2_ref},
                    },
                    "inst-ok",
                )
                self.assertEqual(len(inst["ops"]), 1)
                # Path B: independent manual add_node on the exact same x2_ref in the SAME decision
                dec2 = s2.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Compare recipe-instantiated vs independent manual node on same-task transform.",
                            "evidence_refs": [s2.materials[0]],
                            "ops": [
                                _make_branch("b_rec"),
                                *inst["ops"],
                                _make_branch("b_man"),
                                {
                                    "op": "add_node",
                                    "branch": "local:b_man",
                                    "node": "local:manual_audit",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": x2_ref}],
                                    "parameters": {},
                                    "question": "Independent manual audit",
                                    "independent_repeat": True,
                                },
                            ],
                        }
                    },
                    "dec2",
                )
                # Confirm binding_extra_refs includes x2_ref cleanly
                drow = s2.conn.execute(
                    "SELECT request_json FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                    (s2.run_id, dec2["decision_ref"]),
                ).fetchone()
                extra_refs = json.loads(drow[0]).get("binding_extra_refs") or []
                self.assertIn(x2_ref, extra_refs)
                self.assertIn(xf1["artifact_ref"], extra_refs)

                nid_rec = dec2["aliases"][inst["ops"][0]["node"]]
                nid_man = dec2["aliases"]["local:manual_audit"]
                res_rec = s2.settle(nid_rec)
                res_man = s2.settle(nid_man)
                self.assertEqual(res_rec["status"], "SUCCEEDED")
                self.assertEqual(res_man["status"], "SUCCEEDED")

                # Compare actual input refs, input sha256s, and scientific outputs between recipe & manual paths
                assets = ArtifactService(s2.conn)
                att_rec = json.loads(
                    s2.conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid_rec,)).fetchone()[0]
                )
                att_man = json.loads(
                    s2.conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid_man,)).fetchone()[0]
                )
                ent_rec = assets.read_input_manifest(att_rec["input_manifest_ref"])["entries"]
                ent_man = assets.read_input_manifest(att_man["input_manifest_ref"])["entries"]
                self.assertEqual([(e["role"], e["artifact_ref"], e["sha256"]) for e in ent_rec],
                                 [(e["role"], e["artifact_ref"], e["sha256"]) for e in ent_man])
                self.assertEqual(ent_rec[0]["artifact_ref"], x2_ref)
                self.assertEqual(assets.read_json(res_rec["result_ref"]), assets.read_json(res_man["result_ref"]))

    # ------------------------------------------------------------------ 3
    def test_03_lease_reissue_native_subagent_and_study1_cross_task_isolation(self):
        """Same-task lease reissue, native_subagent transform, and Study 1 cross-task isolation across all 4 gates."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            work = td_path / "ws"
            f1 = _write_telemetry(td_path / "t1.json", site_id="S1", m1=10.0)
            with ResearchStudy(
                work,
                spec_updates={
                    "project": "step12-iso",
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [{"path": str(f1), "role": "raw_telemetry"}],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0")
                # Seed & save a recipe first
                d0 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Seed node for recipe",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                _make_branch("b0"),
                                {
                                    "op": "add_node",
                                    "branch": "local:b0",
                                    "node": "local:n0",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                                    "parameters": {},
                                    "question": "Seed",
                                },
                            ],
                        }
                    },
                    "d0",
                )
                nid0 = d0["aliases"]["local:n0"]
                self.assertEqual(s.settle(nid0)["status"], "SUCCEEDED")
                lead1 = s.next_actor("run")
                saved = s.call(
                    lead1,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "iso-rec",
                        "version": "1",
                        "title": "Isolation test recipe",
                        "nodes": [{"slot": "audit", "node_id": nid0}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": s.materials[0]}],
                        "id_alignment": "site_id",
                        "missing_values": "none",
                        "units": "kWh",
                    },
                    "save-iso",
                )

                # Open an auxiliary module awaiting guidance so we can test gx_reply_module too
                mod_open = s.call(
                    lead1,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Await guidance",
                        "expected_delivery": "Report",
                        "input_refs": [s.materials[0]],
                        "operation_key": "mod-guide",
                        "capabilities": [],
                        "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_request_guidance", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "tokens": 4000, "worker_tasks": 2},
                    },
                    "open-m",
                )
                mod_actor = s.bind(mod_open["task_id"])
                s.call(mod_actor, "gx_request_guidance", {"reason": "Need attachment?", "operation_key": "g-req-1"}, "req-g")

                # Re-advance to a clean Lead task T_cur (with a fresh cursor)
                s.call(lead1, v6_native.DECIDE, {"decision": draft(_make_branch("b_wake"))}, "d-wake")
                lead_cur = s.next_actor("run")
                s.call(lead_cur, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-cur")
                cur_row = s.roots._binding(lead_cur.thread)
                cur_task_id = cur_row["task_id"]

                # 1) Create transform X_before in T_cur
                x_before = s.call(
                    lead_cur,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[0]],
                        "code": _transform_telemetry_code(scale=1.2),
                        "output_filename": "before_reissue.json",
                    },
                    "xf-before",
                )["artifact_ref"]

                # 2) Simulate mid-turn in-place lease_reissued on the EXACT SAME task_id (using real store.release_lease/issue_lease)
                old_lease = cur_row["lease_id"]
                with store.transaction(s.conn, transaction_owner="Test", operation="lease_reissue", run_id=s.run_id):
                    old_obj = store.validate_lease(s.conn, old_lease, task_id=cur_task_id)
                    store.release_lease(s.conn, old_obj["lease_id"])
                    reissued_obj = store.issue_lease(
                        s.conn,
                        task_id=cur_task_id,
                        owner=old_obj["owner"],
                        principal=lead_cur.thread,
                        worker_role=old_obj["worker_role"],
                        attempt=old_obj["attempt"],
                        seconds=3600,
                    )
                    new_lease = reissued_obj["lease_id"]
                    s.conn.execute("UPDATE tasks SET lease_id=? WHERE task_id=? AND lease_id=?", (new_lease, cur_task_id, old_lease))
                    s.conn.execute("UPDATE p0_roots SET lease_id=? WHERE root_key=?", (new_lease, cur_row["root_key"]))
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="p0.transport.lease_reissued",
                        actor="gx",
                        subject_kind="lease",
                        subject_id=new_lease,
                        payload={"turn_id": lead_cur.turn, "prior_lease": old_lease, "task_id": cur_task_id, "thread_id": lead_cur.thread},
                    )

                # Old lease MUST be refused by _authority
                old_id = {
                    "run_id": s.run_id, "task_id": cur_task_id, "lease_id": old_lease,
                    "thread_id": lead_cur.thread, "turn_id": lead_cur.turn, "call_id": "old-lease-call",
                }
                with self.assertRaises(ScopeDenied):
                    v6_recipes.authorize(s.conn, old_id, v6_recipes.INSTANTIATE, {"inputs": {"raw_telemetry": x_before}})

                # New lease (same task_id) SUCCEEDS binding X_before via gx_instantiate_recipe
                inst_reissued = s.call(
                    lead_cur,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:b_reissue",
                        "prefix": "preiss",
                        "inputs": {"raw_telemetry": x_before},
                    },
                    "inst-reissued",
                )
                self.assertEqual(len(inst_reissued["ops"]), 1)

                # 3) Delegated native_subagent same-task transform -> Lead can bind via instantiate & decide
                cur_id_sub = _identity_for(s, lead_cur, "xf-sub-call")
                prep_sub = python_transform.prepare(
                    s.conn,
                    **cur_id_sub,
                    args={
                        "inputs": [s.materials[0]],
                        "code": _transform_telemetry_code(scale=1.3),
                        "output_filename": "subagent_out.json",
                    },
                    actor_kind="native_subagent",
                    actor_thread_id="sub_thread_1",
                    actor_turn_id="sub_turn_1",
                    actor_call_id="sub_call_1",
                )
                with store.transaction(s.conn, transaction_owner="Test", operation="commit_sub_xf", run_id=s.run_id):
                    sub_res = python_transform.commit(s.conn, prep_sub)
                x_sub = sub_res["artifact_ref"]
                inst_sub = s.call(
                    lead_cur,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:b_sub",
                        "prefix": "psub",
                        "inputs": {"raw_telemetry": x_sub},
                    },
                    "inst-sub",
                )
                self.assertEqual(len(inst_sub["ops"]), 1)

                # 4) Study 1 cross-task counterexample: earlier-task transform published AFTER T_cur's cursor
                #    (NOT in T_cur.visible_refs_json!)
                prev_task_id = s.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' AND task_id<>? ORDER BY rowid LIMIT 1",
                    (s.run_id, cur_task_id),
                ).fetchone()[0]
                assets = ArtifactService(s.conn)
                art_prev = assets.publish_bytes(
                    namespace=f"{s.run_id}/transforms",
                    rel_path="xform_prev_task/late_prev.json",
                    kind=python_transform.ARTIFACT_KIND,
                    data=Path(f1).read_bytes(),
                    media_type="application/json",
                    run_id=s.run_id,
                    task_id=prev_task_id,
                    origin="BACKEND",
                    actor="prev-thread",
                    provenance={"scope": "run", "task_id": prev_task_id, "parent_artifact_refs": [s.materials[0]]},
                    evidence_origin={"kind": "DERIVED_SAME_SOURCE", "activity_id": "xform_prev_task", "parents": [s.materials[0]]},
                )
                with store.transaction(s.conn, transaction_owner="Test", operation="seed_prev_task_xf", run_id=s.run_id):
                    s.conn.execute(
                        """INSERT INTO p0_derived_transforms(
                            transform_id, run_id, scope, task_id, thread_id, turn_id, call_id, operation_key,
                            artifact_ref, artifact_sha256, parent_refs_json, parent_sha256s_json, script_sha256,
                            output_filename, media_type, bytes, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            "xform_prev_task", s.run_id, "run", prev_task_id, "prev-thread", "prev-turn", "prev-call",
                            None, art_prev.artifact_ref, art_prev.sha256, json.dumps([s.materials[0]]),
                            json.dumps({s.materials[0]: "0" * 64}), "1" * 64, "late_prev.json",
                            "application/json", art_prev.bytes, clock.now_iso(),
                        ),
                    )
                x_prev = art_prev.artifact_ref

                # x_prev MUST be refused at ALL 4 gates: instantiate, python_transform, decide, reply_module
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_cur,
                        v6_recipes.INSTANTIATE,
                        {
                            "recipe": saved["reference"],
                            "digest": saved["digest"],
                            "branch": "local:b_prev",
                            "prefix": "pprev",
                            "inputs": {"raw_telemetry": x_prev},
                        },
                        "inst-prev-denied",
                    )
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_cur,
                        "gx_python_transform",
                        {"inputs": [x_prev], "code": _transform_telemetry_code(scale=1.0), "output_filename": "launder.json"},
                        "xf-prev-denied",
                    )
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_cur,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "rationale": "Attempt binding cross-task transform",
                                "evidence_refs": [s.materials[0]],
                                "ops": [
                                    _make_branch("b_prev_dec"),
                                    {
                                        "op": "add_node",
                                        "branch": "local:b_prev_dec",
                                        "node": "local:n_prev",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": x_prev}],
                                        "parameters": {},
                                        "question": "Should fail",
                                    },
                                ],
                            }
                        },
                        "dec-prev-denied",
                    )
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_cur,
                        module_guidance.REPLY_TOOL,
                        {
                            "module_instance_id": mod_open["module_instance_id"],
                            "message": "Forwarding prev-task transform",
                            "attachment_refs": [x_prev],
                        },
                        "reply-prev-denied",
                    )

                # Valid decision with x_sub MUST put ONLY current-task transforms in binding_extra_refs (NEVER x_prev)
                dec_ok = s.call(
                    lead_cur,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Use valid current-task subagent transform.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [_make_branch("b_sub"), *inst_sub["ops"]],
                        }
                    },
                    "dec-sub-ok",
                )
                extra_refs = json.loads(
                    s.conn.execute(
                        "SELECT request_json FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                        (s.run_id, dec_ok["decision_ref"]),
                    ).fetchone()[0]
                ).get("binding_extra_refs") or []
                self.assertIn(x_before, extra_refs)
                self.assertIn(x_sub, extra_refs)
                self.assertNotIn(x_prev, extra_refs)

    # ------------------------------------------------------------------ 4
    def test_04_post_cursor_module_laundering_blocked_at_all_4_gates_and_module_receipt_filter(self):
        """Post-cursor module transform blocked at all 4 Lead gates & module operation_receipts counterexample."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            work = td_path / "ws"
            f1 = _write_telemetry(td_path / "m1.json", site_id="M1", m1=10.0)
            with ResearchStudy(
                work,
                spec_updates={
                    "project": "step12-mod",
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [{"path": str(f1), "role": "raw_telemetry"}],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0")
                d0 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Seed recipe step",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                _make_branch("b0"),
                                {
                                    "op": "add_node", "branch": "local:b0", "node": "local:n0",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                                    "parameters": {}, "question": "Seed",
                                },
                            ],
                        }
                    },
                    "d0",
                )
                nid0 = d0["aliases"]["local:n0"]
                self.assertEqual(s.settle(nid0)["status"], "SUCCEEDED")
                lead_saver = s.next_actor("run")
                saved = s.call(
                    lead_saver,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "mod-rec", "version": "1", "title": "Mod test recipe",
                        "nodes": [{"slot": "audit", "node_id": nid0}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": s.materials[0]}],
                        "id_alignment": "site_id", "missing_values": "none", "units": "kWh",
                    },
                    "save-m",
                )
                # End the SAVE turn and bind a fresh Lead whose frozen tool_names_json genuinely includes gx_instantiate_recipe!
                s.call(lead_saver, v6_native.DECIDE, {"decision": draft(_make_branch("b_post_save_m"))}, "d-post-save-m")
                lead_frozen = s.next_actor("run")
                frozen_tools = json.loads(s.roots._binding(lead_frozen.thread)["tool_names_json"])
                self.assertIn(v6_recipes.INSTANTIATE, frozen_tools)

                # Positive control on lead_frozen with valid visible material BEFORE opening M1 / testing x_mod:
                ctrl_inst = s.call(
                    lead_frozen,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"], "digest": saved["digest"],
                        "branch": "local:b_mod_ctrl", "prefix": "pmodctrl",
                        "inputs": {"raw_telemetry": s.materials[0]},
                    },
                    "lead-inst-ctrl",
                )
                self.assertEqual(len(ctrl_inst["ops"]), 1)

                # Open module M1 (produces transform + releases report AFTER lead_frozen's cursor) and M2 (guidance)
                m1_open = s.call(
                    lead_frozen,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Transform telemetry", "expected_delivery": "Transformed artifact",
                        "input_refs": [s.materials[0]], "operation_key": "open-m1",
                        "capabilities": [], "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_python_transform", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 6, "tokens": 6000, "worker_tasks": 2},
                    },
                    "open-m1",
                )
                m2_open = s.call(
                    lead_frozen,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Await attachment", "expected_delivery": "Report",
                        "input_refs": [s.materials[0]], "operation_key": "open-m2",
                        "capabilities": [], "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_request_guidance", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 6, "tokens": 6000, "worker_tasks": 2},
                    },
                    "open-m2",
                )
                m1 = s.bind(m1_open["task_id"])
                m2 = s.bind(m2_open["task_id"])
                s.call(m2, "gx_request_guidance", {"reason": "Need telemetry?", "operation_key": "g-m2"}, "g-m2")

                # M1 produces x_mod and releases its report AFTER lead_frozen's frozen cursor!
                x_mod = s.call(
                    m1,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[0]],
                        "code": _transform_telemetry_code(scale=1.5),
                        "output_filename": "m1_xform.json",
                    },
                    "m1-xf",
                )["artifact_ref"]
                s.call(m1, "gx_read_artifact", {"ref": s.materials[0]}, "m1-read-orig")
                s.call(m1, "gx_read_artifact", {"ref": x_mod}, "m1-read-xf")
                s.report(m1, x_mod, text="M1 transformed telemetry ready.")

                # While lead_frozen is still at its pre-report cursor, ALL 4 Lead gates MUST REFUSE x_mod!
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_frozen,
                        "gx_python_transform",
                        {"inputs": [x_mod], "code": _transform_telemetry_code(scale=1.0), "output_filename": "launder.json"},
                        "lead-launder-denied",
                    )
                with patch.object(v6_recipes, "authorize", wraps=v6_recipes.authorize) as auth_spy:
                    with self.assertRaises(ScopeDenied) as inst_deny_err:
                        s.call(
                            lead_frozen,
                            v6_recipes.INSTANTIATE,
                            {
                                "recipe": saved["reference"], "digest": saved["digest"],
                                "branch": "local:b_mod_deny", "prefix": "pmodd",
                                "inputs": {"raw_telemetry": x_mod},
                            },
                            "lead-inst-denied",
                        )
                self.assertGreaterEqual(auth_spy.call_count, 1, "Must enter v6_recipes.authorize rather than failing on tool grant")
                self.assertIn("Recipe inputs must be visible", str(inst_deny_err.exception))
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_frozen,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "rationale": "Attempt post-cursor module transform",
                                "evidence_refs": [s.materials[0]],
                                "ops": [
                                    _make_branch("b_mod_dec"),
                                    {
                                        "op": "add_node", "branch": "local:b_mod_dec", "node": "local:n_md",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": x_mod}],
                                        "parameters": {}, "question": "Should fail",
                                    },
                                ],
                            }
                        },
                        "lead-dec-denied",
                    )
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_frozen,
                        module_guidance.REPLY_TOOL,
                        {
                            "module_instance_id": m2_open["module_instance_id"],
                            "message": "Forwarding post-cursor module transform",
                            "attachment_refs": [x_mod],
                        },
                        "lead-reply-denied",
                    )

                # Advance Lead to a fresh brief AFTER M1 report release -> x_mod is now in frozen visible_refs_json!
                s.call(lead_frozen, v6_native.DECIDE, {"decision": draft(_make_branch("b_refresh"))}, "d-refresh")
                lead_next = s.next_actor("run")
                next_task_row = s.conn.execute(
                    "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?",
                    (s.roots._binding(lead_next.thread)["task_id"],),
                ).fetchone()
                self.assertIn(x_mod, json.loads(next_task_row[0]))
                # All 4 gates now LEGALLY ALLOW x_mod!
                xf_after = s.call(
                    lead_next,
                    "gx_python_transform",
                    {"inputs": [x_mod], "code": _transform_telemetry_code(scale=1.1), "output_filename": "after_refresh.json"},
                    "lead-xf-ok",
                )
                self.assertTrue(xf_after["artifact_ref"])
                inst_after = s.call(
                    lead_next,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"], "digest": saved["digest"],
                        "branch": "local:b_mod_ok", "prefix": "pmodok",
                        "inputs": {"raw_telemetry": x_mod},
                    },
                    "lead-inst-ok",
                )
                self.assertEqual(len(inst_after["ops"]), 1)
                s.call(
                    lead_next,
                    module_guidance.REPLY_TOOL,
                    {
                        "module_instance_id": m2_open["module_instance_id"],
                        "message": "Forwarding refreshed module transform",
                        "attachment_refs": [x_mod],
                    },
                    "lead-reply-ok",
                )

                # Part B (Codex R02 §1): Module-side _allowed_input_refs with operation_receipts counterexample!
                # Open M3 BEFORE lead_next consumes its turn with DECIDE below.
                m3_open = s.call(
                    lead_next,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 2,
                        "focus": "Test module receipt filtering", "expected_delivery": "Report",
                        "input_refs": [s.materials[0]], "operation_key": "open-m3",
                        "capabilities": [], "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_python_transform", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 6, "tokens": 6000, "worker_tasks": 2},
                    },
                    "open-m3",
                )
                # Complete the 4th refreshed Lead gate (DECIDE) with inst_after["ops"] and verify adopted node binds x_mod!
                dec_after = s.call(
                    lead_next,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Adopt refreshed module transform via instantiated recipe ops.",
                            "evidence_refs": [s.materials[0], x_mod],
                            "ops": [_make_branch("b_mod_ok"), *inst_after["ops"]],
                        }
                    },
                    "lead-dec-ok",
                )
                nid_after = dec_after["aliases"][inst_after["ops"][0]["node"]]
                adopted_spec = json.loads(
                    s.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid_after,)).fetchone()[0]
                )
                self.assertIn(x_mod, adopted_spec["inputs"])
                self.assertEqual(s.settle(nid_after)["status"], "SUCCEEDED")
                m3 = s.bind(m3_open["task_id"])
                m3_mid = m3_open["module_instance_id"]
                m3_row = s.roots._binding(m3.thread)
                m3_mod = s.conn.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (m3_mid,)).fetchone()
                m3_task = s.conn.execute(
                    "SELECT dt.*, t.kind, c.event_cursor, c.snapshot_json FROM v6_decision_tasks dt "
                    "JOIN tasks t USING(task_id) JOIN research_contexts c USING(context_ref) WHERE dt.task_id=?",
                    (m3_row["task_id"],),
                ).fetchone()

                # Same-task transform in M3
                x_m3_same = s.call(
                    m3,
                    "gx_python_transform",
                    {"inputs": [s.materials[0]], "code": _transform_telemetry_code(scale=1.0), "output_filename": "m3_same.json"},
                    "m3-xf-same",
                )["artifact_ref"]

                # Synthetic other-task transform in M3 that appears in BOTH p0_derived_transforms AND operation_receipts
                # AFTER m3_task["event_cursor"] (not in m3_task.visible_refs_json!), plus ordinary attachment & child report ref
                assets = ArtifactService(s.conn)
                art_other_xf = assets.publish_bytes(
                    namespace=f"{s.run_id}/transforms", rel_path="xform_m3_other/other.json",
                    kind=python_transform.ARTIFACT_KIND, data=Path(f1).read_bytes(), media_type="application/json",
                    run_id=s.run_id, task_id="other_mod_task", origin="BACKEND", actor="other-th",
                    provenance={"scope": m3_mod["scope"], "task_id": "other_mod_task"},
                )
                art_plain_att = assets.publish_bytes(
                    namespace=f"{s.run_id}/attachments", rel_path="plain_att.json",
                    kind="run_input", data=b'{"note": 1}', media_type="application/json",
                    run_id=s.run_id, task_id=m3_row["task_id"], origin="BACKEND", actor="lead",
                )
                art_child_rep = assets.publish_bytes(
                    namespace=f"{s.run_id}/reports", rel_path="child_rep.json",
                    kind="module_report_bundle", data=b'{"child": true}', media_type="application/json",
                    run_id=s.run_id, task_id=m3_row["task_id"], origin="BACKEND", actor="child",
                )
                with store.transaction(s.conn, transaction_owner="Test", operation="seed_m3_receipt", run_id=s.run_id):
                    s.conn.execute(
                        """INSERT INTO p0_derived_transforms(
                            transform_id, run_id, scope, task_id, thread_id, turn_id, call_id, operation_key,
                            artifact_ref, artifact_sha256, parent_refs_json, parent_sha256s_json, script_sha256,
                            output_filename, media_type, bytes, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            "xform_m3_other", s.run_id, m3_mod["scope"], "other_mod_task", "other-th", "other-tu",
                            "other-c", None, art_other_xf.artifact_ref, art_other_xf.sha256, "[]", "{}", "2" * 64,
                            "other.json", "application/json", art_other_xf.bytes, clock.now_iso(),
                        ),
                    )
                    # Record in v62.module.tool_completed so operation_receipts() returns it!
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v62.module.tool_completed", actor="other-th",
                        subject_kind="module", subject_id=m3_mid,
                        payload={"tool": "gx_python_transform", "artifact_refs": [art_other_xf.artifact_ref, art_child_rep.artifact_ref]},
                    )
                    grant_doc = json.loads(m3_mod["grant_json"])
                    grant_doc["guidance_attachment_refs"] = [art_plain_att.artifact_ref]
                    s.conn.execute("UPDATE v62_modules SET grant_json=? WHERE module_instance_id=?", (json.dumps(grant_doc), m3_mid))

                m3_mod_fresh = s.conn.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (m3_mid,)).fetchone()
                # Verify v62_modules.visible_refs ITSELF still surfaces art_other_xf via operation_receipts...
                raw_mod_vis = set(v62_modules.visible_refs(s.conn, m3_mod_fresh, through_event=m3_task["event_cursor"]))
                self.assertIn(art_other_xf.artifact_ref, raw_mod_vis)
                # ...yet _allowed_input_refs MUST exclude art_other_xf while keeping x_m3_same, plain attachment, and child report!
                allowed_m3 = python_transform._allowed_input_refs(
                    s.conn, m3_task, m3_row["lease_id"], m3.thread, m3.turn, m3_mod_fresh
                )
                self.assertNotIn(art_other_xf.artifact_ref, allowed_m3)
                self.assertIn(x_m3_same, allowed_m3)
                self.assertIn(art_plain_att.artifact_ref, allowed_m3)
                self.assertIn(art_child_rep.artifact_ref, allowed_m3)
                # Once frozen into a refreshed brief's visible_refs_json, art_other_xf IS allowed:
                refreshed_task = dict(m3_task)
                refreshed_task["visible_refs_json"] = json.dumps(
                    [*json.loads(m3_task["visible_refs_json"]), art_other_xf.artifact_ref]
                )
                allowed_refreshed = python_transform._allowed_input_refs(
                    s.conn, refreshed_task, m3_row["lease_id"], m3.thread, m3.turn, m3_mod_fresh
                )
                self.assertIn(art_other_xf.artifact_ref, allowed_refreshed)

    # ------------------------------------------------------------------ 5
    def test_05_retraction_zero_parent_toctou_opkey_and_macro_holdout_gates(self):
        """Retraction (direct/indirect, 2-tx TOCTOU, op_key), zero-parent pure compute, & unchanged holdout/macro gates."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            work = td_path / "ws"
            f_bad = _write_telemetry(td_path / "bad.json", site_id="SBAD", m1=10.0)
            f_good = _write_telemetry(td_path / "good.json", site_id="SGOOD", m1=20.0)
            with ResearchStudy(
                work,
                spec_updates={
                    "project": "step12-retract",
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(f_bad), "role": "raw_telemetry_bad"},
                        {"path": str(f_good), "role": "raw_telemetry_good"},
                    ],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0")
                d0 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Seed telemetry recipe",
                            "evidence_refs": [s.materials[1]],
                            "ops": [
                                _make_branch("b0", budget_jobs=2),
                                {
                                    "op": "add_node", "branch": "local:b0", "node": "local:n0",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[1]}],
                                    "parameters": {}, "question": "Seed",
                                },
                            ],
                        }
                    },
                    "d0",
                )
                nid0 = d0["aliases"]["local:n0"]
                self.assertEqual(s.settle(nid0)["status"], "SUCCEEDED")
                lead = s.next_actor("run")
                saved = s.call(
                    lead,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "retract-rec", "version": "1", "title": "Retract test recipe",
                        "nodes": [{"slot": "audit", "node_id": nid0}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": s.materials[1]}],
                        "id_alignment": "site_id", "missing_values": "none", "units": "kWh",
                    },
                    "save-r",
                )
                # Open guidance module for reply_module retraction check + also test macro handoff gates
                mg_open = s.call(
                    lead,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Guidance target", "expected_delivery": "Report",
                        "input_refs": [s.materials[1]], "operation_key": "open-mg",
                        "capabilities": [], "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_request_guidance", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "tokens": 4000, "worker_tasks": 2},
                    },
                    "open-mg",
                )
                mg_actor = s.bind(mg_open["task_id"])
                s.call(mg_actor, "gx_request_guidance", {"reason": "Attach?", "operation_key": "g-mg"}, "g-mg")
                # Advance Lead once after gx_save_recipe so frozen tool_names_json includes gx_instantiate_recipe
                s.call(lead, v6_native.DECIDE, {"decision": draft(_make_branch("b_post_save", budget_jobs=2))}, "d-post-save")
                lead = s.next_actor("run")

                # 1) Zero-parent pure computation (inputs=[]): ORIGIN_UNPROVEN, ALLOWED for computation, REFUSED for require_origins!
                pure_code = (
                    "import json; from pathlib import Path\n"
                    "doc = {'site_id': 'PURE', 'intervals': ["
                    "{'ts': '2026-12-17T00:00:00Z', 'main_kwh': 5.0, 'submeters': {'a': 3.0, 'b': 2.0}},"
                    "{'ts': '2026-12-17T01:00:00Z', 'main_kwh': 7.0, 'submeters': {'a': 4.0, 'b': 3.0}}"
                    "], 'reported_loss_kwh': 0.0}\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps(doc), encoding='utf-8')\n"
                )
                x_pure = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [], "code": pure_code, "output_filename": "pure_synth.json"},
                    "xf-pure",
                )["artifact_ref"]
                self.assertEqual(
                    v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_pure).reason_code,
                    "ORIGIN_UNPROVEN",
                )
                # Formal provenance MUST still refuse zero-parent transform (never promoted!)
                with self.assertRaises(ScopeDenied):
                    derived_handoff.require_origins(s.conn, s.run_id, [x_pure], recipient=lead.thread)
                # Computation paths MUST allow zero-parent transform (chain + instantiate + decide + settle!)
                x_pure_chain = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [x_pure], "code": _transform_telemetry_code(scale=2.0), "output_filename": "pure_chain.json"},
                    "xf-pure-chain",
                )["artifact_ref"]
                inst_pure = s.call(
                    lead,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"], "digest": saved["digest"],
                        "branch": "local:b_pure", "prefix": "ppure",
                        "inputs": {"raw_telemetry": x_pure_chain},
                    },
                    "inst-pure",
                )
                dec_pure = s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run zero-parent pure computation through recipe.",
                            "evidence_refs": [s.materials[1]],
                            "ops": [_make_branch("b_pure", budget_jobs=2), *inst_pure["ops"]],
                        }
                    },
                    "dec-pure",
                )
                self.assertEqual(s.settle(dec_pure["aliases"][inst_pure["ops"][0]["node"]])["status"], "SUCCEEDED")

                # Refresh Lead after pure settlement for clean retraction + TOCTOU testing
                lead_r = s.next_actor("run")
                x_direct = s.call(
                    lead_r,
                    "gx_python_transform",
                    {"inputs": [s.materials[0]], "code": _transform_telemetry_code(scale=1.1), "output_filename": "direct_bad.json"},
                    "xf-direct",
                )["artifact_ref"]
                x_indirect = s.call(
                    lead_r,
                    "gx_python_transform",
                    {"inputs": [x_direct], "code": _transform_telemetry_code(scale=1.2), "output_filename": "indirect_bad.json"},
                    "xf-indirect",
                )["artifact_ref"]
                x_valid = s.call(
                    lead_r,
                    "gx_python_transform",
                    {"inputs": [s.materials[1]], "code": _transform_telemetry_code(scale=1.3), "output_filename": "valid_good.json"},
                    "xf-valid",
                )["artifact_ref"]

                # Phase 23B-1: same-turn unread derived handoff to ad_hoc@1 SUCCEEDS (marked full_body_confirmed=False,
                # 0 read receipts), while formal citation (derived_handoff.immediate_refs) STILL rejects!
                ah_opened = s.call(
                    lead_r,
                    v62_native.OPEN,
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 2,
                        "focus": "Ad hoc without readback", "expected_delivery": "Report",
                        "input_refs": [x_valid], "operation_key": "open-ah-noread",
                        "capabilities": [], "method_choices": [],
                        "tools": ["gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "tokens": 4000, "worker_tasks": 2},
                    },
                    "open-ah-noread",
                )
                ah_snap = json.loads(
                    s.conn.execute(
                        "SELECT snapshot_json FROM v62_modules WHERE module_instance_id=?",
                        (ah_opened["module_instance_id"],),
                    ).fetchone()[0]
                )
                self.assertFalse(ah_snap["materials"][0].get("full_body_confirmed", True))
                s.call(
                    lead_r,
                    v62_native.CANCEL,
                    {"module_instance_id": ah_opened["module_instance_id"], "reason": "Cleanup", "operation_key": "cancel-ah-noread"},
                    "cancel-ah-noread",
                )
                with self.assertRaises(ScopeDenied) as cite_err:
                    derived_handoff.immediate_refs(s.conn, _identity_for(s, lead_r, "cite-check"), (x_valid,))
                self.assertEqual(cite_err.exception.details.get("reason"), "derived_delivery_required")
                # (b) consultation (non-ad_hoc@1 / consultation branch) with same-turn transform -> ScopeDenied (frozen visible_refs)
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead_r,
                        v62_native.OPEN,
                        {
                            "module_id": "ad_hoc", "module_version": "1", "round": 2,
                            "focus": "Consultation cannot bypass frozen visible_refs", "expected_delivery": "Report",
                            "input_refs": [x_valid], "operation_key": "open-consult-noread",
                            "consultation_kind": "consultation",
                            "capabilities": [], "method_choices": [],
                            "tools": ["gx_read_artifact", "gx_submit_module_report"],
                            "sub_budget": {"api_calls": 4, "tokens": 4000, "worker_tasks": 2},
                        },
                        "open-consult-noread",
                    )

                # Prepare TWO-TRANSACTION TOCTOU artifacts BEFORE retracting s.materials[0]:
                # (i) v6_decisions.prepare while s.materials[0] is valid
                id_dec_toctou = _identity_for(s, lead_r, "dec-toctou")
                plan_toctou = v6_decisions.prepare(
                    s.conn,
                    **id_dec_toctou,
                    decision={
                        "rationale": "Prepare decision before retraction",
                        "evidence_refs": [s.materials[1]],
                        "ops": [
                            _make_branch("b_toctou"),
                            {
                                "op": "add_node", "branch": "local:b_toctou", "node": "local:n_toc",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": x_indirect}],
                                "parameters": {}, "question": "TOCTOU check",
                            },
                        ],
                    },
                )
                # (ii) python_transform.prepare (normal path) while s.materials[0] is valid
                id_xf_toctou = _identity_for(s, lead_r, "xf-toctou")
                prep_xf_toctou = python_transform.prepare(
                    s.conn,
                    **id_xf_toctou,
                    args={"inputs": [x_indirect], "code": _transform_telemetry_code(scale=1.0), "output_filename": "toc_norm.json"},
                )
                # (iii) python_transform operation_key hit path: commit first while valid, prepare 2nd hit, THEN retract!
                s.call(
                    lead_r,
                    "gx_python_transform",
                    {
                        "inputs": [x_direct], "code": _transform_telemetry_code(scale=1.5),
                        "output_filename": "opkey_first.json", "operation_key": "opk-retract-1",
                    },
                    "xf-opk-1",
                )
                id_opk_toctou = _identity_for(s, lead_r, "xf-opk-2")
                prep_opk_toctou = python_transform.prepare(
                    s.conn,
                    **id_opk_toctou,
                    args={
                        "inputs": [x_direct], "code": _transform_telemetry_code(scale=1.5),
                        "output_filename": "opkey_first.json", "operation_key": "opk-retract-1",
                    },
                )
                self.assertTrue(prep_opk_toctou.get("reused"))

                # NOW retract s.materials[0] in a SEPARATE SQLite transaction!
                _retract_source_artifact(s.conn, s.run_id, s.materials[0])

                # All 3 prepared commits MUST FAIL in their commit transaction with derived_origin_retracted!
                with self.assertRaises(ScopeDenied) as err_dec_toc:
                    v6_decisions.commit(s.conn, plan_toctou)
                self.assertEqual(err_dec_toc.exception.details.get("reason"), "derived_origin_retracted")

                with self.assertRaises(ScopeDenied) as err_xf_toc:
                    with store.transaction(s.conn, transaction_owner="Test", operation="xf_toc", run_id=s.run_id):
                        python_transform.commit(s.conn, prep_xf_toctou)
                self.assertEqual(err_xf_toc.exception.details.get("reason"), "derived_origin_retracted")

                with self.assertRaises(ScopeDenied) as err_opk_toc:
                    with store.transaction(s.conn, transaction_owner="Test", operation="opk_toc", run_id=s.run_id):
                        python_transform.commit(s.conn, prep_opk_toctou)
                self.assertEqual(err_opk_toc.exception.details.get("reason"), "derived_origin_retracted")

                # Direct & 2-hop indirect retracted transforms refused across all 4 gates:
                for bad_ref, tag in ((x_direct, "dir"), (x_indirect, "ind")):
                    with self.assertRaises(ScopeDenied) as e1:
                        s.call(
                            lead_r,
                            v6_recipes.INSTANTIATE,
                            {
                                "recipe": saved["reference"], "digest": saved["digest"],
                                "branch": f"local:b_r_{tag}", "prefix": f"pr{tag}",
                                "inputs": {"raw_telemetry": bad_ref},
                            },
                            f"inst-r-{tag}",
                        )
                    self.assertEqual(e1.exception.details.get("reason"), "derived_origin_retracted")
                    with self.assertRaises(ScopeDenied) as e2:
                        s.call(
                            lead_r,
                            "gx_python_transform",
                            {"inputs": [bad_ref], "code": _transform_telemetry_code(scale=1.0), "output_filename": f"r_{tag}.json"},
                            f"xf-r-{tag}",
                        )
                    self.assertEqual(e2.exception.details.get("reason"), "derived_origin_retracted")
                    with self.assertRaises(ScopeDenied) as e3:
                        s.call(
                            lead_r,
                            module_guidance.REPLY_TOOL,
                            {"module_instance_id": mg_open["module_instance_id"], "message": "Retracted", "attachment_refs": [bad_ref]},
                            f"rep-r-{tag}",
                        )
                    self.assertEqual(e3.exception.details.get("reason"), "derived_origin_retracted")
                    with self.assertRaises(ScopeDenied) as e4:
                        s.call(
                            lead_r,
                            v6_native.DECIDE,
                            {
                                "decision": {
                                    "rationale": f"Pre-prepare retracted decide ({tag})",
                                    "evidence_refs": [s.materials[1]],
                                    "ops": [
                                        _make_branch(f"b_rd_{tag}"),
                                        {
                                            "op": "add_node", "branch": f"local:b_rd_{tag}", "node": f"local:n_rd_{tag}",
                                            "capability": METER_CAP,
                                            "inputs": [{"role": "raw_telemetry", "ref": bad_ref}],
                                            "parameters": {}, "question": "Should refuse pre-prepare",
                                        },
                                    ],
                                }
                            },
                            f"dec-r-{tag}",
                        )
                    self.assertEqual(e4.exception.details.get("reason"), "derived_origin_retracted")

                # Unrelated valid transform x_valid in the EXACT SAME task is NOT poisoned!
                inst_ok = s.call(
                    lead_r,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"], "digest": saved["digest"],
                        "branch": "local:b_val_ok", "prefix": "pvalok",
                        "inputs": {"raw_telemetry": x_valid},
                    },
                    "inst-val-ok",
                )
                self.assertEqual(len(inst_ok["ops"]), 1)
                # Holdout isolation check: same-turn derived_transform descended from holdout input is STILL refused!
                from gx_core.p0 import recipe_holdout
                held = recipe_holdout.Holdout(s.conn, s.materials[1])
                with self.assertRaises(SchemaInvalid):
                    held.require_development([x_valid])

                # Frozen retracted transform (after Lead refresh via settling valid x_valid node!) is ALSO refused!
                dec_post_r = s.call(
                    lead_r,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run valid x_valid node while bad transforms are retracted.",
                            "evidence_refs": [s.materials[1]],
                            "ops": [_make_branch("b_val_ok", budget_jobs=2), *inst_ok["ops"]],
                        }
                    },
                    "d-post-r",
                )
                self.assertEqual(s.settle(dec_post_r["aliases"][inst_ok["ops"][0]["node"]])["status"], "SUCCEEDED")
                lead_after = s.next_actor("run")
                after_vis = json.loads(
                    s.conn.execute(
                        "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?",
                        (s.roots._binding(lead_after.thread)["task_id"],),
                    ).fetchone()[0]
                )
                self.assertIn(x_indirect, after_vis)
                with self.assertRaises(ScopeDenied) as e_frz:
                    s.call(
                        lead_after,
                        v6_recipes.INSTANTIATE,
                        {
                            "recipe": saved["reference"], "digest": saved["digest"],
                            "branch": "local:b_frz_r", "prefix": "pfrzr",
                            "inputs": {"raw_telemetry": x_indirect},
                        },
                        "inst-frz-r",
                    )
                self.assertEqual(e_frz.exception.details.get("reason"), "derived_origin_retracted")

    # ------------------------------------------------------------------ 6
    def test_06_v6_jobs_deferred_runtime_binding_parked_resume_and_evidence_gate_retraction(self):
        """Deferred runtime binding + parked resume retraction (Codex R02 §2) & evidence_gate retraction (Codex R03)."""
        # Part A: Deferred 3-slot authorized_lookup binding (test_arch_division_step36.py:361-412 pattern)
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            tri_code = (
                "import json, os, sys; a, b, c, out_dir = sys.argv[1:5]; "
                "va, vb, vc = (json.loads(open(p).read())['v'] for p in (a, b, c)); "
                "os.makedirs(out_dir, exist_ok=True); "
                "open(os.path.join(out_dir, 'result.json'), 'w').write(json.dumps(dict(values=[va, vb, vc])))"
            )
            emit_c_code = (
                "import json, os, sys; src, out_dir = sys.argv[1:3]; "
                "os.makedirs(out_dir, exist_ok=True); "
                "open(os.path.join(out_dir, 'result.json'), 'w').write(json.dumps(dict(v=99)))"
            )
            f_src_b = work / "src_b.json"
            f_src_b.write_text(json.dumps({"v": 77}), encoding="utf-8")
            f_src_b_good = work / "src_b_good.json"
            f_src_b_good.write_text(json.dumps({"v": 88}), encoding="utf-8")

            def _bind(ctx, capability, refs, parameters):
                doc_a = ctx.read_json(refs[0])
                opts = ctx.matching_materials([doc_a.get("lookup_sha256")])
                if len(opts) != 1:
                    ctx.binding_error("b", "Require unique authorized lookup material for b", opts)
                return {"a": refs[0], "b": opts[0], "c": refs[1]}, dict(parameters)

            def _register_custom_caps(conn, rid):
                ctx_adm = Ctx(conn=conn, principal=Principal(subject="test", scope="operator"))
                shipped.ensure(ctx_adm, shipped.GRID)
                base_bundle = registry.candidate(conn, shipped.GRID)["bundle"]
                specs = [
                    ("step12-emit-c", ["{env.python}", "-I", "-B", "-c", emit_c_code, "{in.a}", "{out.dir}"], {}),
                    (
                        "step12-tri-defer",
                        ["{env.python}", "-I", "-B", "-c", tri_code, "{in.a}", "{in.b}", "{in.c}", "{out.dir}"],
                        {"gx.method_contract/1": {"input_slots": {"b": {"authorized_lookup": True}}}},
                    ),
                ]
                for cap_id, argv, dom in specs:
                    bundle = json.loads(ids.canonical_json(base_bundle))
                    bundle.pop("parser", None)
                    bundle["manifest"]["capability_id"] = cap_id
                    bundle["manifest"]["entry"] = {"argv_template": argv}
                    bundle["manifest"]["outputs"] = [{"kind": "file:analysis", "name": "result.json", "required": True, "nature": "analysis"}]
                    if dom:
                        bundle["manifest"]["applicable_domain"] = dom
                    cap = f"{cap_id}@1"
                    registry.register_candidate(ctx_adm, bundle)
                    with store.transaction(conn, transaction_owner="Test", operation="grant_cap", run_id=rid):
                        conn.execute(
                            "UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id=? AND version='1'",
                            (cap_id,),
                        )
                        view = registry.candidate(conn, cap)
                        digest = shipped.portable_digest(view["bundle"])
                        arow = registry.asset_row(conn, cap_id, "1")
                        caps = json.loads(conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0])
                        caps[cap] = digest
                        conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps), rid))
                        rinp = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        grant_entry = {
                            "capability_version": cap, "capability_id": cap_id, "version": "1",
                            "portable_sha256": digest, "manifest_sha256": arow["content_sha256"],
                            "content_artifact_ref": arow["content_artifact_ref"],
                        }
                        rinp["inputs"]["capability_catalog"].append(grant_entry)
                        pb = rinp.get("plugin_binding") or rinp["inputs"].get("plugin_binding")
                        if isinstance(pb, dict) and isinstance(pb.get("capabilities"), list):
                            pb["capabilities"].append({k: grant_entry[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")})
                        for key_list in (rinp["inputs"].get("capabilities"), rinp["inputs"].get("p0_spec", {}).get("capabilities")):
                            if isinstance(key_list, list):
                                key_list.append(cap)
                        if isinstance(rinp["inputs"].get("pi_method_groups"), dict):
                            rinp["inputs"]["pi_method_groups"].setdefault("*", []).append(cap)
                        conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp), rid))

            with ResearchStudy(
                work / "defer_fresh",
                spec_updates={
                    "input_files": [
                        {"path": str(f_src_b), "role": "src_b"},
                        {"path": str(f_src_b_good), "role": "src_b_good"},
                    ],
                },
            ) as s:
                _register_custom_caps(s.conn, s.run_id)
                # Create transforms x_b (from src_b) and x_b_good (from src_b_good), plus pointer docs a_bad / a_good
                x_b_res = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[0]],
                        "code": "import json; from pathlib import Path\nd = json.loads(Path(INPUTS[0]['path']).read_text())\nPath(OUTPUT_PATH).write_text(json.dumps({'v': d['v'] + 1}))\n",
                        "output_filename": "xb.json",
                    },
                    "xf-xb",
                )
                x_bg_res = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[1]],
                        "code": "import json; from pathlib import Path\nd = json.loads(Path(INPUTS[0]['path']).read_text())\nPath(OUTPUT_PATH).write_text(json.dumps({'v': d['v'] + 1}))\n",
                        "output_filename": "xbg.json",
                    },
                    "xf-xbg",
                )
                a_bad = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [],
                        "code": f"import json; from pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({{'v': 10, 'lookup_sha256': {x_b_res['sha256']!r}}}))\n",
                        "output_filename": "a_bad.json",
                    },
                    "xf-abad",
                )["artifact_ref"]
                a_good = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [],
                        "code": f"import json; from pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({{'v': 10, 'lookup_sha256': {x_bg_res['sha256']!r}}}))\n",
                        "output_filename": "a_good.json",
                    },
                    "xf-agood",
                )["artifact_ref"]

                orig_method = goal_plugins.method
                prov = SimpleNamespace(validate=None, bind=_bind, dependencies=None, science_contract=None, project=None)

                def _patched_method(c, r, cap, **kw):
                    if cap == "step12-tri-defer@1":
                        return prov
                    return orig_method(c, r, cap, **kw)

                with patch.object(goal_plugins, "method", side_effect=_patched_method):
                    dec = s.call(
                        s.lead,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "rationale": "Test deferred lookup binding fresh compile, parked resume, and valid control.",
                                "evidence_refs": [s.materials[0], s.materials[1]],
                                "ops": [
                                    _make_branch("b_def", budget_jobs=8),
                                    {
                                        "op": "add_node", "branch": "local:b_def", "node": "local:u_c",
                                        "capability": "step12-emit-c@1", "inputs": [s.materials[1]],
                                        "parameters": {}, "question": "Emit c",
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_def", "node": "local:n_fresh",
                                        "capability": "step12-tri-defer@1", "inputs": [a_bad, "local:u_c"],
                                        "depends_on": ["local:u_c"], "parameters": {}, "question": "Deferred fresh compile",
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_def", "node": "local:n_parked",
                                        "capability": "step12-tri-defer@1", "inputs": [a_bad, "local:u_c"],
                                        "depends_on": ["local:u_c"], "parameters": {}, "question": "Deferred parked resume",
                                        "independent_repeat": True,
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_def", "node": "local:n_good",
                                        "capability": "step12-tri-defer@1", "inputs": [a_good, "local:u_c"],
                                        "depends_on": ["local:u_c"], "parameters": {}, "question": "Valid control",
                                    },
                                ],
                            }
                        },
                        "dec-defer",
                    )
                    n_uc = dec["aliases"]["local:u_c"]
                    n_fresh = dec["aliases"]["local:n_fresh"]
                    n_parked = dec["aliases"]["local:n_parked"]
                    n_good = dec["aliases"]["local:n_good"]

                    # Settle ONLY upstream u_c without advancing n_fresh / n_parked / n_good yet!
                    self.assertEqual(_settle_single_node(s.conn, s.run_id, n_uc)["status"], "SUCCEEDED")
                    # Pre-compile n_parked into v6_job_attempts (simulating a parked request waiting on resource/hold!)
                    node_parked = v6_jobs._node(s.conn, s.run_id, n_parked)
                    spec_parked = json.loads(node_parked["spec_json"])
                    gi = []
                    refs_p = v6_jobs._dependencies(s.conn, node_parked, spec_parked, check_all=True, graph_inputs=gi)
                    v6_jobs._compile(s.conn, node_parked, refs_p, graph_inputs=gi)
                    self.assertIsNotNone(
                        s.conn.execute("SELECT 1 FROM v6_job_attempts WHERE node_id=?", (n_parked,)).fetchone()
                    )
                    self.assertIsNone(
                        s.conn.execute("SELECT 1 FROM v6_job_attempts WHERE node_id=?", (n_fresh,)).fetchone()
                    )

                    # NOW retract s.materials[0] (parent of x_b) BEFORE advancing n_fresh & n_parked!
                    _retract_source_artifact(s.conn, s.run_id, s.materials[0])
                    v6_jobs.advance(s.conn, s.run_id)
                    # Settle n_good to completion
                    res_good = s.settle(n_good)
                    self.assertEqual(res_good["status"], "SUCCEEDED")

                    for nid_bad in (n_fresh, n_parked):
                        nrow = v6_jobs._node(s.conn, s.run_id, nid_bad)
                        self.assertEqual(nrow["status"], "FAILED", f"{nid_bad} should FAIL after parent retraction")
                        self.assertIsNone(nrow["job_id"], f"{nid_bad} must NOT submit a Job")
                        inc = s.conn.execute(
                            "SELECT failure_code FROM p0_fault_incidents i WHERE i.run_id=? "
                            "AND EXISTS (SELECT 1 FROM json_each(i.affected_node_ids_json) a WHERE a.value=?) "
                            "ORDER BY i.rowid DESC LIMIT 1",
                            (s.run_id, nid_bad),
                        ).fetchone()
                        self.assertIsNotNone(inc, f"Missing p0_fault_incidents record for {nid_bad}")
                        self.assertEqual(inc[0], "derived_origin_retracted")

        # Part B (Codex R03): evidence_gate.source_ref retraction BEFORE v62_evidence.require_ready
        # (covers BOTH condition-true & condition-false branches + valid un-retracted control + unrelated node!)
        for retract_parent in (True, False):
            with self.subTest(retract_parent=retract_parent), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                f_a = _write_telemetry(td_path / "gate_a.json", site_id="SA", m1=15.0)
                f_b = _write_telemetry(td_path / "gate_b.json", site_id="SB", m1=25.0)
                with ResearchStudy(
                    td_path / "ws_gate",
                    spec_updates={
                        "research_effort": "medium",
                        "capabilities": [METER_CAP],
                        "input_files": [
                            {"path": str(f_a), "role": "raw_telemetry_a"},
                            {"path": str(f_b), "role": "raw_telemetry_b"},
                        ],
                    },
                ) as s:
                    s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "qg")
                    # A = valid transform derived from f_a (s.materials[0]); B = f_b (s.materials[1])
                    ref_a = s.call(
                        s.lead,
                        "gx_python_transform",
                        {"inputs": [s.materials[0]], "code": _transform_telemetry_code(scale=1.0), "output_filename": "a_xf.json"},
                        "xf-a",
                    )["artifact_ref"]
                    ref_b = s.materials[1]
                    dec = s.call(
                        s.lead,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "rationale": "Dual-material evidence_gate test (t1 measures A, t2_true/t2_false process B).",
                                "evidence_refs": [s.materials[0], s.materials[1]],
                                "ops": [
                                    _make_branch("b_gate", budget_jobs=6),
                                    {
                                        "op": "add_node", "branch": "local:b_gate", "node": "local:t1",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": ref_a}],
                                        "parameters": {}, "question": "Measure A",
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_gate", "node": "local:t2_true",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": ref_b}],
                                        "depends_on": ["local:t1"],
                                        "parameters": {}, "question": "Process B if A monotonic",
                                        "evidence_gate": {
                                            "producer_node": "local:t1", "producer_version": 1,
                                            "output_name": "telemetry_series.json", "source_role": "raw_telemetry",
                                            "source_ref": ref_a, "pointer": "/timestamps_monotonic",
                                            "equals": True, "require_lead_review": False,
                                        },
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_gate", "node": "local:t2_false",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": ref_b}],
                                        "depends_on": ["local:t1"],
                                        "parameters": {}, "question": "Process B if A non-monotonic",
                                        "independent_repeat": True,
                                        "evidence_gate": {
                                            "producer_node": "local:t1", "producer_version": 1,
                                            "output_name": "telemetry_series.json", "source_role": "raw_telemetry",
                                            "source_ref": ref_a, "pointer": "/timestamps_monotonic",
                                            "equals": False, "require_lead_review": False,
                                        },
                                    },
                                    {
                                        "op": "add_node", "branch": "local:b_gate", "node": "local:t_other",
                                        "capability": METER_CAP,
                                        "inputs": [{"role": "raw_telemetry", "ref": ref_b}],
                                        "parameters": {}, "question": "Unrelated valid B node",
                                        "independent_repeat": True,
                                    },
                                ],
                            }
                        },
                        "dec-gate",
                    )
                    n_t1 = dec["aliases"]["local:t1"]
                    n_true = dec["aliases"]["local:t2_true"]
                    n_false = dec["aliases"]["local:t2_false"]
                    n_other = dec["aliases"]["local:t_other"]

                    # Settle ONLY t1 while f_a is valid; t2_true & t2_false remain PENDING with no job_id!
                    self.assertEqual(_settle_single_node(s.conn, s.run_id, n_t1)["status"], "SUCCEEDED")
                    self.assertEqual(v6_jobs._node(s.conn, s.run_id, n_true)["status"], "PENDING")
                    self.assertEqual(v6_jobs._node(s.conn, s.run_id, n_false)["status"], "PENDING")
                    self.assertIsNone(v6_jobs._node(s.conn, s.run_id, n_true)["job_id"])
                    self.assertIsNone(v6_jobs._node(s.conn, s.run_id, n_false)["job_id"])

                    if retract_parent:
                        _retract_source_artifact(s.conn, s.run_id, s.materials[0])
                        orig_rr = v62_evidence.require_ready
                        rr_calls: list[str] = []

                        def _spy_rr(c, n, sp):
                            rr_calls.append(n["node_id"])
                            return orig_rr(c, n, sp)

                        with patch.object(v62_evidence, "require_ready", side_effect=_spy_rr):
                            v6_jobs.advance(s.conn, s.run_id)
                        self.assertEqual(rr_calls, [], "require_ready must NOT be called when evidence_gate.source_ref is retracted")
                        for nid_g in (n_true, n_false):
                            nr = v6_jobs._node(s.conn, s.run_id, nid_g)
                            self.assertEqual(nr["status"], "FAILED")
                            self.assertIsNone(nr["job_id"])
                            inc = s.conn.execute(
                                "SELECT failure_code FROM p0_fault_incidents i WHERE i.run_id=? "
                                "AND EXISTS (SELECT 1 FROM json_each(i.affected_node_ids_json) a WHERE a.value=?) "
                                "ORDER BY i.rowid DESC LIMIT 1",
                                (s.run_id, nid_g),
                            ).fetchone()
                            self.assertIsNotNone(inc, f"Missing p0_fault_incidents record for {nid_g}")
                            self.assertEqual(inc[0], "derived_origin_retracted")
                        self.assertEqual(s.settle(n_other)["status"], "SUCCEEDED")
                    else:
                        self.assertEqual(s.settle(n_true)["status"], "SUCCEEDED")
                        v6_jobs.advance(s.conn, s.run_id)
                        self.assertEqual(v6_jobs._node(s.conn, s.run_id, n_false)["status"], "BLOCKED")
                        self.assertEqual(s.settle(n_other)["status"], "SUCCEEDED")


if __name__ == "__main__":
    unittest.main()
