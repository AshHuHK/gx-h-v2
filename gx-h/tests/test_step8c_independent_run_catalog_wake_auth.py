"""Step 8C acceptance suite: T1 independent run scope & governance chain, T2 bounded catalog reuse & method skip,
T3a unified wake/event_key & honest diagnostics signature, and T4.2 unified authorized_scope & per-root closure."""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import CloseStudy
from acceptance.v62a.interleavings_fixture import draft
from gx_core import config as gx_config
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    atomic_select,
    capability_summary,
    capability_views,
    catalog_index,
    catalog_resources,
    catalog_survey,
    cli,
    intent,
    intent_text,
    operator,
    v62_catalog,
    v62_lead,
    v62_reports,
    v6_decisions,
    v6_goal,
    v6_macro_recipes,
    v6_native,
    v6_recipes,
    workspace,
)
from gx_core.persistence import records, store
from gx_core.plugins import catalog as plugin_catalog, goal as goal_plugins, manifest as plugin_manifest


def _write_plugin_pkg(
    install_root: Path,
    *,
    pid: str,
    version: str,
    deps: list[dict] | None = None,
    cap_name: str | None = None,
) -> dict:
    """Create a real valid installed plugin package on disk and return its workflow_packages entry + pin doc."""
    pkg_dir = install_root / pid / version
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "plugin.py").write_text("def register(api):\n    return None\n", encoding="utf-8")
    manifest_doc = {
        "id": pid,
        "version": version,
        "api_version": plugin_manifest.API_VERSION,
        "kind": "tool_provider",
        "gx_compat": ">=0.1",
        "entrypoint": "plugin:register",
        "dependencies": deps or [],
        "extensions": [],
    }
    (pkg_dir / "gx_plugin.json").write_text(json.dumps(manifest_doc, indent=2), encoding="utf-8")
    sha = plugin_catalog.package_digest(pkg_dir)
    return {
        "entry": {"path": f"{pid}/{version}", "sha256": sha},
        "pin": {"id": pid, "version": version, "sha256": sha},
    }


class TestStep8CIndependentRunCatalogWakeAuth(unittest.TestCase):
    # ------------------------------------------------------------------
    # Pack 1 (T1): Independent run objective + closed-anchor governance
    # ------------------------------------------------------------------

    def _member(self, conn, project: str, key: str, **spec):
        with store.transaction(conn):
            run = records.create_run(
                conn,
                objective=spec.get("objective", f"Study {key}"),
                project_ref=project,
                actor="test",
                inputs={"inputs": {"p0": True, "p0_spec": spec}},
            )
            ref = workspace.attach_run(
                conn, run, project_ref=project, run_key=key, profile_name="p0", spec=spec, actor="test"
            )
            conn.execute("UPDATE runs SET budget_ref=? WHERE run_id=?", (ref, run))
        return run, ref

    def _local_change(self, conn, run_id: str, mid: str, *edits):
        action = {
            "kind": "change",
            "items": [
                {"item_id": key, "item_type": kind, "expected_version": ver, "value": val}
                for key, kind, ver, val in edits
            ],
        }
        res = operator.submit(operator.local_context(conn), run_id, action, mid)["result"]
        if isinstance(res, dict) and res.get("status") == "awaiting_confirmation":
            intent_text.mark_displayed_together(conn, [(mid, res)])
        return res

    def _confirm(self, conn, run_id: str, mid: str, preview: dict):
        action = {
            "kind": "confirm",
            "change_id": preview["change_id"],
            "preview_sha256": preview["preview_sha256"],
        }
        if preview.get("required_confirmation"):
            action["acknowledge_consequences"] = preview["required_confirmation"]["acknowledge_consequences"]
        return operator.submit(operator.local_context(conn), run_id, action, mid)["result"]

    def test_01_t1_independent_run_isolation_and_hard_governance_sharing(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state_dir = directory / "state"
            mat1 = directory / "m1.json"
            mat2 = directory / "m2.json"
            mat1.write_text('{"x": 1}\n', encoding="utf-8")
            mat2.write_text('{"x": 2}\n', encoding="utf-8")

            budget = {
                "job_submissions": 2, "api_calls": 10, "tokens": 20000,
                "cpu_seconds": 60, "gpu_jobs": 0, "gpu_minutes": 0, "worker_tasks": 8, "wall_hours": 1,
            }
            ws_budget = {k: v * 6 for k, v in budget.items()}

            cfg_shared = directory / "shared.json"
            cfg_shared.write_text(json.dumps({
                "project": "t1-demo",
                "research_effort": "quick",
                "capabilities": ["artifact-analysis@1"],
                "plugins": [],
                "input_files": [{"path": str(mat1), "role": "data"}],
                "workspace_budget": ws_budget,
                "run_budget": budget,
            }))
            cfg_indep_1 = directory / "indep1.json"
            cfg_indep_1.write_text(json.dumps({
                "project": "t1-demo",
                "research_effort": "quick",
                "capabilities": ["artifact-analysis@1"],
                "plugins": [],
                "input_files": [{"path": str(mat2), "role": "data"}],
                "workspace": {"objective_scope": "run"},
                "workspace_budget": ws_budget,
                "run_budget": budget,
            }))
            cfg_indep_bad = directory / "indep_bad.json"
            cfg_indep_bad.write_text(json.dumps({
                "project": "t1-demo",
                "research_effort": "quick",
                "capabilities": ["artifact-analysis@1"],
                "plugins": [],
                "workspace": {"objective_scope": "invalid_scope"},
                "workspace_budget": ws_budget,
                "run_budget": budget,
            }))

            with patch.object(cli, "run_until_stopped", side_effect=lambda conn, _, rid, timeout: cli.snapshot(conn, rid)), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([
                    "research", "--state", str(state_dir), "--run-key", "shared-a",
                    "--goal", "Shared question alpha", "--goal-config", str(cfg_shared),
                ]), 0)

                # Legacy shared run with different objective is still rejected.
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_mismatch = cli.main([
                        "research", "--state", str(state_dir), "--run-key", "shared-mismatch",
                        "--goal", "Different shared question", "--goal-config", str(cfg_shared),
                    ])
                self.assertNotEqual(rc_mismatch, 0)
                self.assertIn("different project Goal", err_buf.getvalue())

                # Invalid workspace.objective_scope is rejected immediately.
                err_buf2 = io.StringIO()
                with contextlib.redirect_stderr(err_buf2):
                    rc_bad = cli.main([
                        "research", "--state", str(state_dir), "--run-key", "indep-bad",
                        "--goal", "Bad scope", "--goal-config", str(cfg_indep_bad),
                    ])
                self.assertNotEqual(rc_bad, 0)
                self.assertIn("objective_scope", err_buf2.getvalue())

                # Independent run in the SAME workspace admits with its own objective and ZERO prior_research.
                self.assertEqual(cli.main([
                    "research", "--state", str(state_dir), "--run-key", "indep-1",
                    "--goal", "Independent question beta", "--goal-config", str(cfg_indep_1),
                ]), 0)

                # Same run-key replay of independent run is idempotent.
                self.assertEqual(cli.main([
                    "research", "--state", str(state_dir), "--run-key", "indep-1",
                    "--goal", "Independent question beta", "--goal-config", str(cfg_indep_1),
                ]), 0)

                # Second independent run in same workspace.
                self.assertEqual(cli.main([
                    "research", "--state", str(state_dir), "--run-key", "indep-2",
                    "--goal", "Independent question gamma", "--goal-config", str(cfg_indep_1),
                ]), 0)

            with contextlib.closing(store.open_store(state_dir / "gx.db")) as conn:
                r_shared = workspace.find_run(conn, run_key="shared-a")
                r_i1 = workspace.find_run(conn, run_key="indep-1")
                r_i2 = workspace.find_run(conn, run_key="indep-2")
                # Legacy spec was NOT backfilled with objective_scope.
                shared_spec = store.loads(r_shared, "inputs_json")["inputs"]["p0_spec"]
                self.assertNotIn("workspace", shared_spec)
                self.assertEqual(intent.read_item(conn, r_shared["run_id"], "objective")["value"], "Shared question alpha")
                self.assertEqual(intent.read_item(conn, r_i1["run_id"], "objective")["value"], "Independent question beta")
                self.assertEqual(intent.read_item(conn, r_i2["run_id"], "objective")["value"], "Independent question gamma")

                # Opening Lead brief for independent run contains ZERO prior_research!
                snap_i1 = json.loads(
                    conn.execute(
                        "SELECT snapshot_json FROM research_contexts WHERE run_id=? ORDER BY version LIMIT 1",
                        (r_i1["run_id"],),
                    ).fetchone()[0]
                )
                self.assertNotIn("prior_research", snap_i1)

                # Ranking hints & objective edits on independent runs do NOT broadcast across runs.
                res_pref = self._local_change(
                    conn, r_i1["run_id"], "i1-hints",
                    ("pref1", "soft_preference", 0, "Prefer fast checks"),
                    ("prio1", "priority", 0, "Focus on beta"),
                    ("opt1", "optimization_target", 0, "Minimize beta error"),
                )
                self.assertEqual(res_pref["status"], "committed")
                for other_id in (r_shared["run_id"], r_i2["run_id"]):
                    active_other = intent.active_items(conn, other_id)
                    self.assertNotIn("pref1", active_other)
                    self.assertNotIn("prio1", active_other)
                    self.assertNotIn("opt1", active_other)

                # Editing objective on indep-1 does NOT affect shared-a or indep-2.
                prev_obj = self._local_change(
                    conn, r_i1["run_id"], "i1-obj-edit",
                    ("objective", "objective", 1, "Revised independent beta"),
                )
                self.assertEqual(prev_obj["status"], "awaiting_confirmation")
                conf_obj = self._confirm(conn, r_i1["run_id"], "i1-obj-confirm", prev_obj)
                self.assertEqual(conf_obj["status"], "committed")
                self.assertEqual(intent.read_item(conn, r_i1["run_id"], "objective")["value"], "Revised independent beta")
                self.assertEqual(intent.read_item(conn, r_shared["run_id"], "objective")["value"], "Shared question alpha")
                self.assertEqual(intent.read_item(conn, r_i2["run_id"], "objective")["value"], "Independent question gamma")

                # All 3 hard governance types DO broadcast across shared & independent open runs!
                res_gov = self._local_change(
                    conn, r_i1["run_id"], "i1-hard-gov",
                    ("ban1", "method_ban", 0, {"forbidden_capabilities": ["dummy-banned@1"]}),
                    ("cap1", "resource_limit", 0, {"resource": "cpu_seconds", "max": 50}),
                    ("hc1", "hard_constraint", 0, {"forbidden_capabilities": ["dummy-hc-banned@1"]}),
                )
                if res_gov["status"] == "awaiting_confirmation":
                    res_gov = self._confirm(conn, r_i1["run_id"], "i1-hard-gov-ok", res_gov)
                self.assertEqual(res_gov["status"], "committed")
                for target_id in (r_shared["run_id"], r_i1["run_id"], r_i2["run_id"]):
                    active_t = intent.active_items(conn, target_id)
                    self.assertIn("ban1", active_t)
                    self.assertIn("cap1", active_t)
                    self.assertIn("hc1", active_t)

    def test_02_t1_closed_anchor_governance_update_and_delete_chain_inheritance(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "gx.db")
            self.addCleanup(conn.close)
            a, _ = self._member(conn, "proj-gov", "A")
            # Anchor A establishes objective + ban1 (v1) + cap1 (v1)
            r0 = self._local_change(
                conn, a, "a-init",
                ("objective", "objective", 0, "Shared Goal"),
                ("ban1", "method_ban", 0, {"forbidden_capabilities": ["old-method@1"]}),
                ("cap1", "resource_limit", 0, {"resource": "cpu_seconds", "max": 100}),
            )
            self.assertEqual(r0["status"], "committed")
            b, _ = self._member(conn, "proj-gov", "B")
            self.assertEqual(intent.read_item(conn, b, "ban1")["version"], 1)

            # Seal Anchor A in v6_goals as CLOSED (so broadcasts skip A and A must remain immutable).
            with store.transaction(conn):
                conn.execute(
                    "INSERT INTO v6_goals(run_id,goal,goal_version,status,capabilities_json,materials_json,limits_json) "
                    "VALUES(?,'Shared Goal',1,'CLOSED','{}','[]','{}')",
                    (a,),
                )

            # B updates ban1 v1->v2 (with confirmation because relaxing old-method@1), then deletes ban1 v2->v3 (removed).
            prev_v2 = self._local_change(
                conn, b, "b-ban-v2",
                ("ban1", "method_ban", 1, {"forbidden_capabilities": ["new-method@1"]}),
            )
            c_v2 = self._confirm(conn, b, "b-ban-v2-ok", prev_v2) if prev_v2["status"] == "awaiting_confirmation" else prev_v2
            self.assertEqual(c_v2["status"], "committed")

            prev_v3 = self._local_change(conn, b, "b-ban-del", ("ban1", "method_ban", 2, None))
            c_v3 = self._confirm(conn, b, "b-ban-del-ok", prev_v3)
            self.assertEqual(c_v3["status"], "committed")

            # B also tightens cap1 v1->v2.
            c_cap2 = self._local_change(conn, b, "b-cap-v2", ("cap1", "resource_limit", 1, {"resource": "cpu_seconds", "max": 40}))
            self.assertEqual(c_cap2["status"], "committed")

            # Anchor A MUST NOT have been modified!
            self.assertEqual(
                conn.execute("SELECT MAX(version) FROM p0_intent_versions WHERE run_id=? AND item_id='ban1'", (a,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT MAX(version) FROM p0_intent_versions WHERE run_id=? AND item_id='cap1'", (a,)).fetchone()[0],
                1,
            )

            # New shared run C1 AND independent run C2 join workspace:
            # Both MUST inherit full version chain [v1, v2, v3(removed)] for ban1 and [v1, v2] for cap1!
            c1, _ = self._member(conn, "proj-gov", "C1")
            c2, _ = self._member(conn, "proj-gov", "C2", workspace={"objective_scope": "run"})
            for target in (c1, c2):
                rows_ban = conn.execute(
                    "SELECT version, status, change_id FROM p0_intent_versions WHERE run_id=? AND item_id='ban1' ORDER BY version",
                    (target,),
                ).fetchall()
                self.assertEqual([(r["version"], r["status"]) for r in rows_ban], [(1, "active"), (2, "active"), (3, "removed")])
                self.assertEqual(rows_ban[-1]["change_id"], c_v3["change_id"])
                self.assertNotIn("ban1", intent.active_items(conn, target))
                self.assertEqual(intent.read_item(conn, target, "cap1")["value"]["max"], 40)
                self.assertEqual(intent.read_item(conn, target, "cap1")["version"], 2)

            # Initial-item conflict check against latest committed chain (even when anchor A had max=100!).
            with self.assertRaisesRegex(SchemaInvalid, "conflicts with current project Intent"):
                self._member(
                    conn, "proj-gov", "C-stale-cap",
                    intent_items=[{"item_id": "cap1", "item_type": "resource_limit", "value": {"resource": "cpu_seconds", "max": 100}}],
                )
            # Initial-item trying to resurrect removed ban1 also conflicts cleanly.
            with self.assertRaisesRegex(SchemaInvalid, "conflicts with current project Intent"):
                self._member(
                    conn, "proj-gov", "C-resurrect-ban",
                    intent_items=[{"item_id": "ban1", "item_type": "method_ban", "value": {"forbidden_capabilities": ["old-method@1"]}}],
                )

            # Subsequent governance edit on B (ban1 v3->v4) commits cleanly onto BOTH C1 and C2 without StaleRevision!
            c_v4 = self._local_change(
                conn, b, "b-ban-v4",
                ("ban1", "method_ban", 3, {"forbidden_capabilities": ["later-ban@1"]}),
            )
            self.assertEqual(c_v4["status"], "committed")
            for target in (b, c1, c2):
                item = intent.read_item(conn, target, "ban1")
                self.assertEqual((item["version"], item["value"]["forbidden_capabilities"]), (4, ["later-ban@1"]))
            # Closed anchor A is STILL untouched at version 1!
            self.assertEqual(
                conn.execute("SELECT MAX(version) FROM p0_intent_versions WHERE run_id=? AND item_id='ban1'", (a,)).fetchone()[0],
                1,
            )

    def test_03_t1_first_independent_then_shared_recovery_and_explicit_successor(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "gx.db")
            self.addCleanup(conn.close)
            # 1) First run is independent -> commits own objective, preference, and shared hard_constraint.
            i1, _ = self._member(conn, "proj-seq", "I1", workspace={"objective_scope": "run"})
            self._local_change(
                conn, i1, "i1-init",
                ("objective", "objective", 0, "Independent Q1"),
                ("pref", "soft_preference", 0, "Independent Pref"),
                ("hc", "hard_constraint", 0, {"forbidden_capabilities": ["hc-v1@1"]}),
            )
            # 2) First shared run S1 joins -> inherits ONLY hc, does NOT hit pending-bootstrap error,
            #    keeps objective & pref in its bootstrap_action!
            s1, _ = self._member(conn, "proj-seq", "S1")
            self.assertNotIn("objective", intent.active_items(conn, s1))
            self.assertNotIn("pref", intent.active_items(conn, s1))
            self.assertEqual(intent.read_item(conn, s1, "hc")["value"], {"forbidden_capabilities": ["hc-v1@1"]})
            boot_s1 = workspace.bootstrap_action(
                conn, s1,
                {"kind": "change", "items": [
                    {"item_id": "objective", "item_type": "objective", "expected_version": 0, "value": "Shared Q"},
                    {"item_id": "hc", "item_type": "hard_constraint", "expected_version": 0,
                     "value": {"forbidden_capabilities": ["hc-v1@1"]}},
                ]},
            )
            self.assertEqual([it["item_id"] for it in boot_s1["items"]], ["objective"])

            # 3) If S1 has NOT committed its bootstrap yet, S2 (shared) MUST still get the pending-bootstrap error!
            s2_pending, _ = self._member(conn, "proj-seq", "S2-pending")
            with self.assertRaisesRegex(ValueError, "initial project Intent is pending"):
                workspace.bootstrap_action(
                    conn, s2_pending,
                    {"kind": "change", "items": [
                        {"item_id": "objective", "item_type": "objective", "expected_version": 0, "value": "Shared Q"},
                    ]},
                )

            # Once S1 commits shared objective & pref, new shared S3 inherits S1's objective & pref (NOT I1's!).
            self._local_change(
                conn, s1, "s1-init",
                ("objective", "objective", 0, "Shared Q"),
                ("pref", "soft_preference", 0, "Shared Pref"),
            )
            s3, _ = self._member(conn, "proj-seq", "S3")
            self.assertEqual(intent.read_item(conn, s3, "objective")["value"], "Shared Q")
            self.assertEqual(intent.read_item(conn, s3, "pref")["value"], "Shared Pref")
            self.assertEqual(intent.read_item(conn, s3, "hc")["value"], {"forbidden_capabilities": ["hc-v1@1"]})

            # 4) Explicit successor of closed independent parent I1 keeps workspace.objective_scope='run':
            #    inherits latest workspace hc (updated by S1 after I1 closed) + parent I1's pref,
            #    and editing pref on successor NEVER broadcasts to unrelated shared S1/S3!
            with store.transaction(conn):
                conn.execute(
                    "INSERT INTO v6_goals(run_id,goal,goal_version,status,capabilities_json,materials_json,limits_json) "
                    "VALUES(?,'Independent Q1',1,'CLOSED','{}','[]','{}')",
                    (i1,),
                )
            prev_hc = self._local_change(
                conn, s1, "s1-hc-v2",
                ("hc", "hard_constraint", 1, {"forbidden_capabilities": ["hc-v1@1", "hc-v2@1"]}),
            )
            if prev_hc["status"] == "awaiting_confirmation":
                self._confirm(conn, s1, "s1-hc-v2-ok", prev_hc)
            succ, _ = self._member(
                conn, "proj-seq", "I1-succ",
                workspace={"objective_scope": "run"},
                predecessor={"parent_run_id": i1},
            )
            self.assertEqual(intent.read_item(conn, succ, "hc")["value"], {"forbidden_capabilities": ["hc-v1@1", "hc-v2@1"]})
            self.assertEqual(intent.read_item(conn, succ, "pref")["value"], "Independent Pref")
            self.assertNotIn("objective", intent.active_items(conn, succ))
            self._local_change(conn, succ, "succ-pref-v2", ("pref", "soft_preference", 1, "Successor Pref v2"))
            self.assertEqual(intent.read_item(conn, s1, "pref")["value"], "Shared Pref")
            self.assertEqual(intent.read_item(conn, s3, "pref")["value"], "Shared Pref")

    # ------------------------------------------------------------------
    # Pack 2 (T2): Bounded dynamic catalog reuse & method-only skip
    # ------------------------------------------------------------------

    def test_04_t2_bounded_dynamic_catalog_reuse_and_method_only_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config = directory / "grant.json"
            config.write_text(json.dumps({
                "research_effort": "quick",
                "capability_collections": [],
                "method_scope_policy": "gx.method_scope/1",
            }))
            with patch.object(cli, "run_until_stopped", side_effect=lambda conn, _, rid, timeout: cli.snapshot(conn, rid)), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([
                    "research", "--state", str(directory / "state"), "--run-key", "t2-study",
                    "--goal", "Check bounded catalog reuse and method skip.", "--goal-config", str(config),
                ]), 0)

            with CloseStudy(directory, reopen=True) as s:
                lead1 = s.next_actor("run")
                # Opening overview populates cache for context 1.
                res1 = s.call(lead1, "gx_query_catalog", {"kind": "all", "pi_method_scope": []}, "open-1")
                # Same context + different call_id -> zero recomputation.
                with patch("gx_core.p0.v62_catalog.query", side_effect=AssertionError("unexpected recompute")):
                    res1_dup = s.call(lead1, "gx_query_catalog", {"kind": "all"}, "open-1-dup")
                self.assertEqual(res1_dup, res1)

                # Same context + same watermark + bumped CANDIDATE_PROJECTION_VERSION -> recomputes!
                calls = []
                real_query = v62_catalog.query
                def counted_query(*args, **kwargs):
                    calls.append((args, kwargs))
                    return real_query(*args, **kwargs)
                with patch.object(v6_recipes, "CANDIDATE_PROJECTION_VERSION", "gx.recipe_candidates/99"), \
                        patch("gx_core.p0.v62_catalog.query", side_effect=counted_query):
                    s.call(lead1, "gx_query_catalog", {"kind": "all"}, "open-1-bump")
                self.assertEqual(len(calls), 1)
                # Survey event STILL written only once for this state_key!
                self.assertEqual(len(s.rows("SELECT event_id FROM events WHERE kind='research.catalog.surveyed'")), 1)

                # Explicit kind="method" (list AND detail) NEVER calls visible_candidates and yields identical output!
                with patch.object(v6_recipes, "visible_candidates", side_effect=AssertionError("must skip recipes")):
                    m_list = s.call(lead1, "gx_query_catalog", {"kind": "method"}, "methods-list")
                    self.assertEqual(m_list["kind"], "method")
                    if m_list["items"]:
                        first_ref = m_list["items"][0]["reference"]
                        m_detail = s.call(
                            lead1, "gx_query_catalog", {"kind": "method", "reference": first_ref}, "methods-detail"
                        )
                        self.assertEqual(m_detail["reference"], first_ref)

                # kind="recipe" (via native MCP) and "workflow" / "工作流" (via catalog_index) DO invoke visible_candidates.
                seen_vc = []
                real_vc = v6_recipes.visible_candidates
                def track_vc(*a, **kw):
                    seen_vc.append(1)
                    return real_vc(*a, **kw)
                with patch.object(v6_recipes, "visible_candidates", side_effect=track_vc):
                    s.call(lead1, "gx_query_catalog", {"kind": "recipe"}, "dyn-recipe")
                self.assertGreaterEqual(len(seen_vc), 1)
                brief_lead1 = s.brief(lead1)
                run_inputs_t2 = v62_catalog._inputs(s.conn, s.run_id)
                for k in ("workflow", "工作流"):
                    seen_vc.clear()
                    with patch.object(v6_recipes, "visible_candidates", side_effect=track_vc):
                        res_w = catalog_index.query(s.conn, s.run_id, brief_lead1, {"kind": k}, run_inputs_t2)
                    self.assertEqual(res_w["kind"], "all")
                    self.assertEqual(res_w["view"], "workflow")
                    self.assertGreaterEqual(len(seen_vc), 1, f"kind={k!r} should invoke visible_candidates")

                # Context change (new snapshot_head_seq H1 -> H2) recomputes even if state_key stays identical!
                # Also verify legacy no-semantic_key fallback refuses cross-context replay.
                survey_ev = res1["survey_event"]
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE events SET payload_json=json_remove(payload_json,'$.semantic_key') WHERE event_id=?",
                        (survey_ev,),
                    )
                    s.conn.execute("DELETE FROM idempotency WHERE scope='catalog.query'")
                # Same context_ref -> legacy fallback replays without calling v62_catalog.query!
                with patch("gx_core.p0.v62_catalog.query", side_effect=AssertionError("legacy same-ctx must replay")):
                    replayed = s.call(lead1, "gx_query_catalog", {"kind": "all"}, "legacy-same-ctx")
                self.assertEqual(replayed, res1)

                # Different context_ref -> legacy fallback MUST NOT replay, recomputes fresh, survey event stays 1!
                orig_ctx = s.conn.execute(
                    "SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead1.task_id,)
                ).fetchone()[0]
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE events SET payload_json=json_set(payload_json,'$.context_ref','other_ctx') WHERE event_id=?",
                        (survey_ev,),
                    )
                    s.conn.execute("DELETE FROM idempotency WHERE scope='catalog.query'")
                calls.clear()
                with patch("gx_core.p0.v62_catalog.query", side_effect=counted_query):
                    s.call(lead1, "gx_query_catalog", {"kind": "all"}, "legacy-diff-ctx")
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(s.rows("SELECT event_id FROM events WHERE kind='research.catalog.surveyed'")), 1)
                # Restore original context_ref
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE events SET payload_json=json_set(payload_json,'$.context_ref',?) WHERE event_id=?",
                        (orig_ctx, survey_ev),
                    )

    # ------------------------------------------------------------------
    # Pack 3 (T3a): Single Lead wake & byte-identical event_key + honest signature
    # ------------------------------------------------------------------

    def test_05_t3a_unified_lead_wake_byte_identical_event_key_and_honest_signature(self):
        # 1) subagent_rejection_escalations no longer accepts decorative through_cursor.
        sig = inspect.signature(v62_reports.subagent_rejection_escalations)
        self.assertNotIn("through_cursor", sig.parameters)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "t3a"
            with ResearchStudy(work) as s:
                # Commit an open_branch-only decision omitting reconsider_when -> triggers empty-branch wake.
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open one empty branch without reconsider_when.",
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:b1",
                                    "hypothesis": "H1 test",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                                }
                            ],
                        }
                    },
                    "open-empty",
                )
                prior = v6_goal._latest(s.conn, s.run_id)
                goal_row = s.conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()
                ob_ev = v6_goal._empty_branch_opening_wake_event(s.conn, s.run_id, prior)
                self.assertIsInstance(ob_ev, int)

                # Case A: ONLY empty-branch fallback -> both _resolve_lead_wake & waiting_for return ob_ev!
                events = v6_goal._events(s.conn, s.run_id, prior["event_cursor"], prior_context=prior["context_ref"])
                should_wake, cursor, key_a, _ = v6_goal._resolve_lead_wake(s.conn, s.run_id, goal_row, prior, events)
                self.assertTrue(should_wake)
                self.assertEqual(cursor, ob_ev)
                w_a = v6_goal.waiting_for(s.conn, s.run_id)
                self.assertEqual(w_a["kind"], "research_event")
                self.assertEqual(w_a["through_cursor"], ob_ev)

                # Case B: Normal wake event (e.g. observation with event_id < ob_ev synthetic test) coexists
                # with empty-branch wake -> normal wake MUST take priority over fallback!
                fake_norm_ev = ob_ev - 1
                fake_events = [{
                    "event_id": fake_norm_ev,
                    "kind": "v6.observation.added",
                    "subject_id": "obs-1",
                    "payload_json": "{}",
                }]
                with patch.object(v6_goal, "_run_wakes", return_value=True), \
                        patch.object(v6_goal, "_events", return_value=fake_events):
                    sw_b, cur_b, key_b, _ = v6_goal._resolve_lead_wake(s.conn, s.run_id, goal_row, prior, fake_events)
                    prep_b = v6_goal._prepare_brief(s.conn, s.run_id)
                    w_b = v6_goal.waiting_for(s.conn, s.run_id)
                self.assertTrue(sw_b)
                self.assertEqual(cur_b, fake_norm_ev)
                self.assertEqual(prep_b[4], fake_norm_ev)
                self.assertEqual(prep_b[5], key_b)
                self.assertEqual(w_b["through_cursor"], fake_norm_ev)

                # Case C: Pending brief corrections (4-element event_key) -> _prepare_brief and waiting_for
                # produce BYTE-IDENTICAL event_key, and after queuing, waiting_for does NOT re-report research_event;
                # when native receipt shrinks pending corrections, both recompute the SAME new 4-element key,
                # and when empty, 3-element key with NO empty list suffix!
                corr_two = [{"fingerprint": "fp-1", "version": 1}, {"fingerprint": "fp-2", "version": 1}]
                corr_one = [{"fingerprint": "fp-2", "version": 1}]
                with patch.object(v6_goal, "_pending_brief_corrections", return_value=corr_two):
                    prep_c = v6_goal._prepare_brief(s.conn, s.run_id)
                    sw_c, cur_c, key_c, _ = v6_goal._resolve_lead_wake(s.conn, s.run_id, goal_row, prior, events)
                    self.assertTrue(sw_c)
                    self.assertEqual(prep_c[5], key_c)
                    expected_4 = ids.sha256_of_obj([
                        goal_row["goal_version"], v6_decisions.head(s.conn, s.run_id), cur_c,
                        [("fp-1", 1), ("fp-2", 1)],
                    ])
                    self.assertEqual(key_c, expected_4)

                    # Persist that task and cancel it (simulating already-delivered task without new decision)
                    task_id = v6_goal.ensure_task(s.conn, s.run_id)
                    self.assertIsNotNone(task_id)
                    with store.transaction(s.conn):
                        v6_goal.cancel_decision(s.conn, s.run_id, task_id, reason="consumed-test")
                    # With the 4-element key recorded in v6_decision_tasks, waiting_for MUST NOT loop!
                    self.assertIsNone(v6_goal._prepare_brief(s.conn, s.run_id))
                    w_after = v6_goal.waiting_for(s.conn, s.run_id)
                    self.assertNotEqual(w_after["kind"], "research_event")

                # Native receipt shrinks pending corrections [c1, c2] -> [c2] while prior is unchanged:
                # BOTH _prepare_brief and waiting_for agree on the exact same new 4-element key!
                with patch.object(v6_goal, "_pending_brief_corrections", return_value=corr_one):
                    prep_shrunk = v6_goal._prepare_brief(s.conn, s.run_id)
                    sw_s, cur_s, key_s, _ = v6_goal._resolve_lead_wake(s.conn, s.run_id, goal_row, prior, events)
                    self.assertTrue(sw_s)
                    self.assertEqual(prep_shrunk[5], key_s)
                    self.assertEqual(v6_goal.waiting_for(s.conn, s.run_id)["kind"], "research_event")

                # When pending corrections shrink to empty [], event_key is 3-element (NO trailing []).
                with patch.object(v6_goal, "_pending_brief_corrections", return_value=[]):
                    _, cur_empty, key_empty, _ = v6_goal._resolve_lead_wake(s.conn, s.run_id, goal_row, prior, events)
                    self.assertEqual(
                        key_empty,
                        ids.sha256_of_obj([goal_row["goal_version"], v6_decisions.head(s.conn, s.run_id), cur_empty]),
                    )

                # Case D: subagent_rejection_escalations never adds unapproved refs to brief["evidence_refs"]
                # and late rejections never mutate an already persisted brief.
                brief_snap = s.brief(s.lead)
                fake_esc = [{"module_instance_id": "m1", "report_ref": "art_unapproved_diag", "completed_refs": ["art_unapproved_node"]}]
                with patch.object(v62_reports, "subagent_rejection_escalations", return_value=fake_esc):
                    brief_copy = json.loads(json.dumps(brief_snap))
                    before_refs = list(brief_copy["evidence_refs"])
                    v62_lead.attach_reports(s.conn, brief_copy, 0, {"report_bytes": 4096, "brief_bytes": 16384})
                    self.assertEqual(brief_copy["subagent_rejection_escalations"], fake_esc)
                    self.assertNotIn("art_unapproved_diag", brief_copy["evidence_refs"])
                    self.assertNotIn("art_unapproved_node", brief_copy["evidence_refs"])
                    self.assertEqual(brief_copy["evidence_refs"][:len(before_refs)], before_refs)

    # ------------------------------------------------------------------
    # Pack 4 (T4.2): Unified authorized_scope + per-root reachable closure
    # ------------------------------------------------------------------

    def test_06_t42_unified_authorized_scope_disable_and_reenable_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "t42_auth"
            with ResearchStudy(work, spec_updates={"capabilities": ["artifact-analysis@1"]}) as s:
                # Pick an active capability in this study and register a saved recipe using it.
                active = goal_plugins.catalog(s.conn, s.run_id)
                self.assertTrue(active)
                cap_row = active[0]
                cap = cap_row["capability_version"]
                mat = s.materials[0]
                mat_meta = ArtifactService(s.conn).describe(mat)
                definition = {
                    "schema": "gx.research-recipe/2",
                    "reference": "step8c-auth-recipe@1",
                    "title": "Auth consistency test recipe",
                    "inputs": {
                        "data": {
                            "kind": mat_meta["kind"],
                            "media_type": mat_meta.get("media_type"),
                        }
                    },
                    "steps": [
                        {
                            "slot": "s1",
                            "capability": cap,
                            "method_digest": cap_row["portable_sha256"],
                            "parameters": {},
                            "inputs": [{"input": "data"}],
                            "outputs": [{"name": "out", "kind": "job_output"}],
                            "depends_on": [],
                            "question": "Run test step",
                        }
                    ],
                    "method_pins": {cap: cap_row["portable_sha256"]},
                    "provider_pins": {cap: v6_recipes.provider_pin(cap_row)},
                }
                card = v6_recipes.publish(s.conn, s.run_id, definition, {"s1": {"node_id": "n0"}})

                # Also add cap to capability_options in runs.inputs_json so raw active_options WOULD have backfilled it!
                run_row = s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                inputs_doc = json.loads(run_row["inputs_json"])
                opt_entry = {"method": cap, "digest": cap_row["portable_sha256"]}
                if cap_row.get("plugin"):
                    opt_entry["provider"] = f"{cap_row['plugin']['id']}@{cap_row['plugin']['version']}"
                    opt_entry["provider_digest"] = cap_row["plugin"]["sha256"]
                inputs_doc["inputs"].setdefault("method_scope", {})["capability_options"] = [opt_entry]
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inputs_doc), s.run_id))

                brief_doc = s.brief(s.lead)
                run_inputs = inputs_doc["inputs"]

                def _check_all_surfaces():
                    q = catalog_index.query(
                        s.conn, s.run_id, brief_doc, {"kind": "recipe"}, run_inputs,
                        can_instantiate_recipe=True, available_tools=frozenset({v6_recipes.INSTANTIATE, "gx_decide_revision"}),
                    )
                    rec_item = next(it for it in q["items"] if it["reference"] == card["reference"])
                    summary = capability_summary.build_summary(s.conn, s.run_id, brief_doc, run_inputs, scope="run")
                    summary_rec_refs = [r["ref"] for r in summary.get("compatible_recipes", ())]
                    summary_meth_refs = [m["ref"] for m in summary.get("top_ready_methods", ())]
                    inst_ok = True
                    try:
                        v6_recipes.instantiate(
                            s.conn, s.run_id,
                            {"recipe": card["reference"], "digest": card["digest"], "inputs": {"data": mat},
                             "prefix": "p1", "branch": "local:b1"},
                        )
                    except ScopeDenied:
                        inst_ok = False
                    return rec_item, summary_rec_refs, summary_meth_refs, inst_ok

                # 1) Enabled: all surfaces agree available / authorized / instantiable.
                rec_on, sum_on, meth_on, inst_on = _check_all_surfaces()
                self.assertEqual(rec_on["status"], "available")
                self.assertTrue(rec_on["execution_granted"])
                self.assertIn(card["reference"], sum_on)
                self.assertIn(cap, meth_on)
                self.assertTrue(inst_on)

                # 2) Explicitly DISABLE cap: brief, catalog, and instantiate ALL flip in lockstep!
                rev = capability_views.current(s.conn, s.run_id)["revision"]
                capability_views.change(s.conn, s.run_id, disable=cap, expected_revision=rev, request_id="dis-1")
                rec_off, sum_off, meth_off, inst_off = _check_all_surfaces()
                self.assertEqual(rec_off["status"], "requires_method")
                self.assertFalse(rec_off["execution_granted"])
                self.assertNotIn(card["reference"], sum_off)
                self.assertNotIn(cap, meth_off)
                self.assertFalse(inst_off)
                # Method itself remains discoverable (not execution_granted) so operator/Lead can re-select it.
                q_meth = catalog_index.query(
                    s.conn, s.run_id, brief_doc, {"kind": "method", "reference": cap}, run_inputs,
                    can_instantiate_recipe=True, available_tools=frozenset({"gx_select_capability", "gx_decide_revision"}),
                )
                self.assertEqual(q_meth["reference"], cap)
                self.assertFalse(q_meth["execution_granted"])

                # 3) Explicitly RE-ENABLE cap: all surfaces flip back to available / authorized!
                rev2 = capability_views.current(s.conn, s.run_id)["revision"]
                capability_views.change(s.conn, s.run_id, enable=cap, expected_revision=rev2, request_id="en-1")
                rec_back, sum_back, meth_back, inst_back = _check_all_surfaces()
                self.assertEqual(rec_back["status"], "available")
                self.assertTrue(rec_back["execution_granted"])
                self.assertIn(card["reference"], sum_back)
                self.assertIn(cap, meth_back)
                self.assertTrue(inst_back)

    def test_07_t42_per_root_reachable_closure_commit_macro_and_preview_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness_root = root / "harness"
            install_root = harness_root / "plugins" / "installed"
            config_dir = root / "config"
            shutil.copytree(gx_config.CONFIG_DIR, config_dir)

            dep_d = _write_plugin_pkg(install_root, pid="org.test.dep-d", version="1.0.0")
            opt_o = _write_plugin_pkg(install_root, pid="org.test.opt-o", version="1.0.0")
            prov_p = _write_plugin_pkg(
                install_root,
                pid="org.test.prov-p",
                version="1.0.0",
                deps=[
                    {"id": "org.test.dep-d", "version": "1.0.0", "optional": False},
                    {"id": "org.test.opt-o", "version": "1.0.0", "optional": True},
                ],
                cap_name="cap-p@1",
            )
            unrel_q = _write_plugin_pkg(
                install_root,
                pid="org.test.unrel-q",
                version="1.0.0",
                cap_name="cap-q@1",
            )
            wp_doc = {
                "plugins": [dep_d["entry"], opt_o["entry"], prov_p["entry"], unrel_q["entry"]],
                "archived_plugins": [],
            }
            (config_dir / "workflow_packages.json").write_text(json.dumps(wp_doc, indent=2), encoding="utf-8")

            pin_d = dep_d["pin"]
            pin_o = opt_o["pin"]
            pin_p = prov_p["pin"]
            pin_q = unrel_q["pin"]
            pin_d_drift = {**pin_d, "sha256": "f" * 64}
            pin_q_other = {"id": "org.test.unrel-q2", "version": "2.0.0", "sha256": "e" * 64}

            with patch.object(gx_config, "HARNESS_ROOT", harness_root), \
                    patch.object(gx_config, "CONFIG_DIR", config_dir):
                # 1) Single-equivalence checks covering old batch [D,P,Q] vs new per-root [D,P],
                #    order shuffle, unrelated Q changes, real D drift, optional O mismatch, and insufficient evidence.
                old_batch = {"plugin": pin_p, "closure": [pin_q, pin_p, pin_d]}
                new_per_root = {"plugin": pin_p, "closure": [pin_d, pin_p]}
                old_other_q = {"plugin": pin_p, "closure": [pin_p, pin_d, pin_q_other]}
                drift_d = {"plugin": pin_p, "closure": [pin_d_drift, pin_p]}
                with_opt = {"plugin": pin_p, "closure": [pin_d, pin_o, pin_p]}
                unknown_owner = {"id": "org.test.missing", "version": "1.0.0", "sha256": "a" * 64}
                unverif_a = {"plugin": unknown_owner, "closure": [unknown_owner, pin_d]}
                unverif_b = {"plugin": unknown_owner, "closure": [unknown_owner, pin_d, pin_q]}

                self.assertEqual(goal_plugins.provider_pin_equivalence(new_per_root, old_batch), "equivalent")
                self.assertEqual(goal_plugins.provider_pin_equivalence(old_batch, new_per_root), "equivalent")
                self.assertEqual(goal_plugins.provider_pin_equivalence(new_per_root, old_other_q), "equivalent")
                self.assertTrue(v6_recipes.provider_pin_matches(new_per_root, old_batch, allow_selectable=False))
                # Real dependency D digest drift -> MISMATCH (even though pin_d_drift is not installed on disk!)
                self.assertEqual(goal_plugins.provider_pin_equivalence(new_per_root, drift_d), "mismatch")
                self.assertFalse(v6_recipes.provider_pin_matches(new_per_root, drift_d, allow_selectable=False))
                # Visible optional dependency O present on one side only -> MISMATCH!
                self.assertEqual(goal_plugins.provider_pin_equivalence(new_per_root, with_opt), "mismatch")
                # Unverifiable owner with differing closures -> insufficient_evidence (NOT equivalent, NOT mismatch)
                self.assertEqual(goal_plugins.provider_pin_equivalence(unverif_a, unverif_b), "insufficient_evidence")
                self.assertFalse(v6_recipes.provider_pin_matches(unverif_a, unverif_b, allow_selectable=False))

                # 2) Verify plugins/goal.for_start writes per-root provider_closure (excluding unrelated Q)
                #    while preserving whole-goal receipt packages (full union [D, P, Q])!
                loaded = goal_plugins._load([goal_plugins._pin(pin_p), goal_plugins._pin(pin_q)])
                p_pkg = loaded.plugins[goal_plugins._pin(pin_p)]
                q_pkg = loaded.plugins[goal_plugins._pin(pin_q)]
                p_closure = {p.pin for p in goal_plugins.dependency_closure(loaded.plugins.values(), p_pkg)}
                q_closure = {p.pin for p in goal_plugins.dependency_closure(loaded.plugins.values(), q_pkg)}
                self.assertNotIn(goal_plugins._pin(pin_q), p_closure)
                self.assertIn(goal_plugins._pin(pin_d), p_closure)
                self.assertIn(goal_plugins._pin(pin_p), p_closure)
                self.assertEqual(q_closure, {goal_plugins._pin(pin_q)})

                dummy_manifest = {"outputs": [], "resources": {}, "inputs": [], "entry": {"argv_template": []}}
                fake_ctx = type("Ctx", (), {"conn": None})()
                with patch.object(
                    goal_plugins, "_discover",
                    return_value={"cap-p@1": (p_pkg, "cap-p@1"), "cap-q@1": (q_pkg, "cap-q@1")},
                ), patch.object(
                    goal_plugins.shipped, "attach",
                    side_effect=lambda ctx, ref, package=None: {
                        "capability_version": ref, "portable_sha256": "2" * 64,
                    },
                ), patch.object(
                    goal_plugins.registry, "candidate",
                    return_value={"manifest": dummy_manifest},
                ):
                    cat_rows, goal_receipt = goal_plugins.for_start(fake_ctx, ["cap-p@1", "cap-q@1"], [])
                by_cap = {r["capability_version"]: r for r in cat_rows}
                p_saved_ids = [x["id"] for x in by_cap["cap-p@1"]["provider_closure"]]
                q_saved_ids = [x["id"] for x in by_cap["cap-q@1"]["provider_closure"]]
                receipt_ids = [x["id"] for x in goal_receipt["packages"]]
                self.assertNotIn("org.test.unrel-q", p_saved_ids)
                self.assertIn("org.test.dep-d", p_saved_ids)
                self.assertIn("org.test.prov-p", p_saved_ids)
                self.assertEqual(q_saved_ids, ["org.test.unrel-q"])
                self.assertTrue({"org.test.dep-d", "org.test.prov-p", "org.test.unrel-q"} <= set(receipt_ids))

                # 3) Verify formal decision_for (v6_recipes.py:425-433), macro delegation (v6_macro_recipes.py:259-262),
                #    AND preview_only fallback in instantiate() & catalog_resources!
                conn = store.open_store(root / "recipes.db")
                self.addCleanup(conn.close)
                rid = "run-t42"
                method_sha = "1" * 64
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,created_at,updated_at) "
                        "VALUES(?,'p42','o42','ACTIVE','b42','{}','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                        (rid,),
                    )
                mat_ref = ArtifactService(conn).publish_bytes(
                    namespace=rid, kind="run_input", rel_path="in.json",
                    data=b'{"v":1}', run_id=rid, media_type="application/json",
                ).artifact_ref
                mat_meta = ArtifactService(conn).describe(mat_ref)

                def _install_run_grant(plugin_doc, closure_docs):
                    grant_row = {
                        "capability_version": "cap-p@1",
                        "portable_sha256": method_sha,
                        "plugin": plugin_doc,
                        "provider_closure": closure_docs,
                    }
                    inputs_payload = {
                        "inputs": {
                            "p0": True,
                            "harness_policy": "gx.harness/2",
                            "capability_catalog": [grant_row],
                            "research_catalog": {
                                "modules": [
                                    {
                                        "module_id": "mod-x",
                                        "version": "1",
                                        "declaration_sha256": "d" * 64,
                                        "plugin": pin_q,
                                        "provider_closure": [pin_q],
                                        "capabilities": ["cap-p@1"],
                                        "tools": ["gx_decide_revision"],
                                        "output": "report",
                                    }
                                ]
                            },
                        },
                        "files": [{"artifact_ref": mat_ref, "path": "in.json", "sha256": mat_meta["sha256"]}],
                    }
                    with store.transaction(conn):
                        conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inputs_payload), rid))
                        if conn.execute("SELECT 1 FROM v6_goals WHERE run_id=?", (rid,)).fetchone():
                            conn.execute(
                                "UPDATE v6_goals SET capabilities_json=? WHERE run_id=?",
                                (json.dumps({"cap-p@1": method_sha}), rid),
                            )
                        else:
                            conn.execute(
                                "INSERT INTO v6_goals(run_id,goal,goal_version,status,capabilities_json,materials_json,limits_json) "
                                "VALUES(?,'o42',1,'OPEN',?,'[]','{}')",
                                (rid, json.dumps({"cap-p@1": method_sha})),
                            )

                def _publish_recipe(ref_name: str, saved_pin: dict):
                    defn = {
                        "schema": "gx.research-recipe/2",
                        "reference": ref_name,
                        "title": ref_name,
                        "inputs": {"data": {"kind": mat_meta["kind"], "media_type": mat_meta.get("media_type")}},
                        "steps": [{
                            "slot": "s1", "capability": "cap-p@1", "method_digest": method_sha,
                            "parameters": {}, "inputs": [{"input": "data"}],
                            "outputs": [{"name": "out", "kind": "job_output"}], "depends_on": [], "question": "q",
                        }],
                        "decision_point": {"step": "s1", "output": "out", "question": "decide"},
                        "method_pins": {"cap-p@1": method_sha},
                        "provider_pins": {"cap-p@1": saved_pin},
                    }
                    return v6_recipes.publish(conn, rid, defn, {"s1": {"node_id": "n1"}})

                # Target run has new per-root [D, P]; saved recipe has old batch [Q, P, D].
                _install_run_grant(pin_p, [pin_d, pin_p])
                card_old = _publish_recipe("rec-old-batch@1", old_batch)
                spec_node = {
                    "capability": "cap-p@1",
                    "parameters": {},
                    "recipe_decision": {"recipe": card_old["reference"], "digest": card_old["digest"], "step": "s1"},
                }
                # Formal decision_for MUST accept old batch [Q, P, D] against new per-root [D, P]!
                pt = v6_recipes.decision_for(conn, spec_node, run_id=rid)
                self.assertEqual(pt["step"], "s1")

                # Macro delegation require_target MUST accept old batch [Q, P, D] against new per-root [D, P]!
                macro_ok = {
                    "modules": [{
                        "slot": "m1", "module_id": "mod-x", "module_version": "1",
                        "declaration_sha256": "d" * 64, "provider": pin_q, "provider_closure": [pin_q],
                        "capabilities": ["cap-p@1"], "tools": ["gx_decide_revision"],
                        "method_options": {}, "method_pins": {"cap-p@1": method_sha},
                        "method_providers": {"cap-p@1": old_batch},
                    }]
                }
                with patch.object(v62_catalog, "resolve", return_value={
                    "module_id": "mod-x", "version": "1", "declaration_sha256": "d" * 64,
                    "plugin": pin_q, "provider_closure": [pin_q], "capabilities": ["cap-p@1"],
                }), patch("gx_core.p0.v62_modules.delegation_options", return_value=(["gx_decide_revision"], {})):
                    self.assertIn("m1", v6_macro_recipes.require_target(conn, rid, macro_ok))

                    # Macro delegation MUST reject real dependency D digest drift!
                    macro_drift = {
                        "modules": [{**macro_ok["modules"][0], "method_providers": {"cap-p@1": drift_d}}]
                    }
                    with self.assertRaises(ScopeDenied):
                        v6_macro_recipes.require_target(conn, rid, macro_drift)

                    # Module's own provider_closure change MUST STILL be strictly rejected!
                    macro_mod_closure = {
                        "modules": [{**macro_ok["modules"][0], "provider_closure": [pin_q, pin_d]}]
                    }
                    with self.assertRaises(ScopeDenied):
                        v6_macro_recipes.require_target(conn, rid, macro_mod_closure)

                # Formal decision_for MUST reject real dependency D digest drift!
                card_drift = _publish_recipe("rec-drift-d@1", drift_d)
                with self.assertRaises(ScopeDenied):
                    v6_recipes.decision_for(
                        conn,
                        {**spec_node, "recipe_decision": {"recipe": card_drift["reference"], "digest": card_drift["digest"], "step": "s1"}},
                        run_id=rid,
                    )

                # Insufficient closure evidence: target & saved share unknown_owner with differing closures ->
                # catalog marks preview_only, instantiate returns preview_only=True omitting recipe_decision,
                # while formal decision_for rejects pinned recipe_decision!
                _install_run_grant(unknown_owner, [unknown_owner, pin_d])
                card_unverif = _publish_recipe("rec-unverif@1", unverif_b)
                brief_min = {"scope": "run", "harness_policy": "gx.harness/2"}
                active_rows = goal_plugins.catalog(conn, rid)
                rows = catalog_resources.rows_for_kind(conn, rid, brief_min, "recipe", active_rows, ())
                unverif_row = next(r for r in rows if r["reference"] == card_unverif["reference"])
                self.assertEqual(unverif_row["status"], "preview_only")
                # Annotate via catalog_index -> callable=True, action="preview_only", execution_granted=False!
                annotated = catalog_index._annotate_row_views_and_workflow(
                    dict(unverif_row, kind="recipe"),
                    "run",
                    can_instantiate_recipe=True,
                    available_tools=frozenset({v6_recipes.INSTANTIATE}),
                    modern=True,
                )
                self.assertTrue(annotated["entry_action"]["callable"])
                self.assertEqual(annotated["entry_action"]["action"], "preview_only")
                self.assertFalse(annotated["execution_granted"])

                # instantiate returns preview_only=True and strips recipe_decision so normal adaptation works!
                with patch(
                    "gx_core.p0.v624_operations._manifest_for_cap",
                    return_value={"resources": {"cpu_threads": 1, "memory_gb": 1, "wall_seconds": 60, "gpu_count": 0}},
                ):
                    prev_ans = v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": card_unverif["reference"], "digest": card_unverif["digest"],
                         "inputs": {"data": mat_ref}, "prefix": "p2", "branch": "local:b2"},
                    )
                self.assertTrue(prev_ans["preview_only"])
                self.assertEqual(prev_ans["provider_equivalence"], "unverified_closure")
                self.assertEqual(prev_ans["unverified_provider_capabilities"], ["cap-p@1"])
                self.assertNotIn("recipe_decision", prev_ans["ops"][0])

                # Formal decision_for MUST STILL reject pinned recipe_decision when closure is unverified!
                with self.assertRaises(ScopeDenied):
                    v6_recipes.decision_for(
                        conn,
                        {**spec_node, "recipe_decision": {"recipe": card_unverif["reference"], "digest": card_unverif["digest"], "step": "s1"}},
                        run_id=rid,
                    )

    def test_08_t1_first_shared_workflow_interrupt_recovery_not_blocked_by_later_member(self):
        """Codex R01 #1: independent first run I + interrupted first shared workflow S1 + later S2 -> S1 recovers cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state_dir = directory / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            conn = store.open_store(state_dir / "gx.db")
            self.addCleanup(conn.close)

            budget = {
                "job_submissions": 2, "api_calls": 10, "tokens": 20000,
                "cpu_seconds": 60, "gpu_jobs": 0, "gpu_minutes": 0, "worker_tasks": 8, "wall_hours": 1,
            }
            ws_budget = {k: v * 6 for k, v in budget.items()}
            mat = directory / "i.json"
            mat.write_text('{"x": 1}\n', encoding="utf-8")
            indep_spec = {
                "project": "t1-recover",
                "mode": "goal",
                "objective": "Independent Goal I",
                "research_effort": "quick",
                "capabilities": ["artifact-analysis@1"],
                "plugins": [],
                "input_files": [{"path": str(mat), "role": "data"}],
                "workspace": {"objective_scope": "run"},
                "workspace_budget": ws_budget,
                "run_budget": budget,
            }
            r_i = cli.start(conn, state_dir, indep_spec, run_key="I")
            self.assertEqual(intent.read_item(conn, r_i["run_id"], "objective")["value"], "Independent Goal I")

            demo = cli.demo_spec()
            s1_spec = {**demo, "project": "t1-recover", "objective": "Shared Workflow Goal S1"}
            s2_spec = {**demo, "project": "t1-recover", "objective": "Shared Workflow Goal S2"}

            # 1) First start of S1 fails inside bootstrap_action after S1 is committed in runs/p0_workspace_runs.
            with patch.object(workspace, "bootstrap_action", side_effect=RuntimeError("simulated crash")):
                with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                    cli.start(conn, state_dir, s1_spec, run_key="S1")

            # 2) Later member S2 joins while S1's objective bootstrap is still pending -> S2 MUST wait.
            with self.assertRaisesRegex(ValueError, "initial project Intent is pending"):
                cli.start(conn, state_dir, s2_spec, run_key="S2")

            # Confirm all 3 member rows (I, S1, S2) are persisted in the workspace.
            self.assertEqual(len(workspace.list_runs(conn)), 3)

            # 3) Retry S1 with its original run_key -> MUST recover cleanly (NOT blocked by later-joined S2!).
            r_s1 = cli.start(conn, state_dir, s1_spec, run_key="S1")
            s1_obj = intent.read_item(conn, r_s1["run_id"], "objective")
            self.assertEqual(s1_obj["value"], "Shared Workflow Goal S1")

            # 4) Retry S2 with its original run_key -> MUST succeed and share S1's exact objective chain!
            r_s2 = cli.start(conn, state_dir, s2_spec, run_key="S2")
            s2_obj = intent.read_item(conn, r_s2["run_id"], "objective")
            self.assertEqual(s2_obj["value"], s1_obj["value"])
            self.assertEqual(s2_obj["change_id"], s1_obj["change_id"])
            self.assertEqual(s2_obj["version"], s1_obj["version"])

            # Independent run I remains completely untouched!
            self.assertEqual(intent.read_item(conn, r_i["run_id"], "objective")["value"], "Independent Goal I")

            # Drain any spawned demo workflow jobs cleanly before TempDir cleanup.
            from gx_core.jobs.service import JobService
            jobs = JobService(conn)
            for row in conn.execute("SELECT job_id FROM jobs").fetchall():
                jobs.wait(row["job_id"], 30)

    def test_09_t42_first_use_selectable_method_closure_positive_and_negative_controls(self):
        """Codex R01 #2: selectable options resolve target closure before promising availability or recipe_decision."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness_root = root / "harness"
            install_root = harness_root / "plugins" / "installed"
            config_dir = root / "config"
            shutil.copytree(gx_config.CONFIG_DIR, config_dir)

            dep_d = _write_plugin_pkg(install_root, pid="org.test.dep-d", version="1.0.0")
            opt_o = _write_plugin_pkg(install_root, pid="org.test.opt-o", version="1.0.0")
            prov_p = _write_plugin_pkg(
                install_root,
                pid="org.test.prov-p",
                version="1.0.0",
                deps=[
                    {"id": "org.test.dep-d", "version": "1.0.0", "optional": False},
                    {"id": "org.test.opt-o", "version": "1.0.0", "optional": True},
                ],
                cap_name="cap-p@1",
            )
            unrel_q = _write_plugin_pkg(install_root, pid="org.test.unrel-q", version="1.0.0", cap_name="cap-q@1")

            pin_d, pin_o, pin_p, pin_q = dep_d["pin"], opt_o["pin"], prov_p["pin"], unrel_q["pin"]
            pin_d_old = {**pin_d, "sha256": "c" * 64}
            unknown_owner = {"id": "org.test.missing", "version": "1.0.0", "sha256": "a" * 64}

            conn = store.open_store(root / "sel.db")
            self.addCleanup(conn.close)
            rid = "run-sel-t42"
            method_sha = "3" * 64
            with store.transaction(conn):
                conn.execute(
                    "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,created_at,updated_at) "
                    "VALUES(?,'p-sel','o-sel','ACTIVE','b-sel','{}','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                    (rid,),
                )
            mat_ref = ArtifactService(conn).publish_bytes(
                namespace=rid, kind="run_input", rel_path="in.json",
                data=b'{"v":1}', run_id=rid, media_type="application/json",
            ).artifact_ref
            mat_meta = ArtifactService(conn).describe(mat_ref)

            def _set_selectable_option(provider_pin_doc: dict):
                inputs_payload = {
                    "inputs": {
                        "p0": True,
                        "harness_policy": "gx.harness/3",
                        "capability_catalog": [],
                        "method_scope": {
                            "capability_options": [{
                                "method": "cap-p@1",
                                "digest": method_sha,
                                "provider": f"{provider_pin_doc['id']}@{provider_pin_doc['version']}",
                                "provider_digest": provider_pin_doc["sha256"],
                            }]
                        },
                    },
                    "files": [{"artifact_ref": mat_ref, "path": "in.json", "sha256": mat_meta["sha256"]}],
                }
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inputs_payload), rid))
                    if conn.execute("SELECT 1 FROM v6_goals WHERE run_id=?", (rid,)).fetchone():
                        conn.execute("UPDATE v6_goals SET capabilities_json='{}' WHERE run_id=?", (rid,))
                    else:
                        conn.execute(
                            "INSERT INTO v6_goals(run_id,goal,goal_version,status,capabilities_json,materials_json,limits_json) "
                            "VALUES(?,'o-sel',1,'OPEN','{}','[]','{}')",
                            (rid,),
                        )

            def _pub(ref_name: str, saved_pin: dict):
                defn = {
                    "schema": "gx.research-recipe/2",
                    "reference": ref_name,
                    "title": ref_name,
                    "inputs": {"data": {"kind": mat_meta["kind"], "media_type": mat_meta.get("media_type")}},
                    "steps": [{
                        "slot": "s1", "capability": "cap-p@1", "method_digest": method_sha,
                        "parameters": {}, "inputs": [{"input": "data"}],
                        "outputs": [{"name": "out", "kind": "job_output"}],
                        "depends_on": [], "question": "q",
                    }],
                    "decision_point": {"step": "s1", "output": "out", "question": "decide"},
                    "method_pins": {"cap-p@1": method_sha},
                    "provider_pins": {"cap-p@1": saved_pin},
                }
                return v6_recipes.publish(conn, rid, defn, {"s1": {"node_id": "n1"}})

            brief_h3 = {"scope": "run", "harness_policy": "gx.harness/3"}
            res_manifest = {
                "entry": {"argv_template": []},
                "resources": {"cpu_threads": 1, "memory_gb": 1, "wall_seconds": 60, "gpu_count": 0},
            }

            with patch.object(gx_config, "HARNESS_ROOT", harness_root), \
                    patch.object(gx_config, "CONFIG_DIR", config_dir):
                _set_selectable_option(pin_p)
                card_dp_q = _pub("sel-saved-dpq@1", {"plugin": pin_p, "closure": [pin_q, pin_p, pin_d]})
                card_dp = _pub("sel-saved-dp@1", {"plugin": pin_p, "closure": [pin_d, pin_p]})
                card_d_old = _pub("sel-saved-dold@1", {"plugin": pin_p, "closure": [pin_d_old, pin_p]})

                # A) Positive control: target catalog has [D, P] (O NOT installed).
                #    Saved old-batch [Q, P, D] differs ONLY by unrelated root Q -> MUST resolve available,
                #    emit recipe_decision, return minimum_budget_limits, and pass formal decision_for!
                (config_dir / "workflow_packages.json").write_text(
                    json.dumps({"plugins": [dep_d["entry"], prov_p["entry"]], "archived_plugins": []}),
                    encoding="utf-8",
                )
                rows_a = catalog_resources.rows_for_kind(conn, rid, brief_h3, "recipe", (), ())
                row_dpq = next(r for r in rows_a if r["reference"] == card_dp_q["reference"])
                self.assertEqual(row_dpq["status"], "available")
                ann_dpq = catalog_index._annotate_row_views_and_workflow(
                    dict(row_dpq, kind="recipe"), "run",
                    can_instantiate_recipe=True, available_tools=frozenset({v6_recipes.INSTANTIATE}), modern=True,
                )
                self.assertTrue(ann_dpq["execution_granted"])
                with patch("gx_core.p0.v624_operations._manifest_for_cap", return_value=res_manifest):
                    ans_dpq = v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": card_dp_q["reference"], "digest": card_dp_q["digest"],
                         "inputs": {"data": mat_ref}, "prefix": "pos", "branch": "local:bpos"},
                    )
                self.assertFalse(ans_dpq.get("preview_only"))
                self.assertIn("recipe_decision", ans_dpq["ops"][0])
                self.assertIn("submission", ans_dpq)
                self.assertIn("minimum_budget_limits", ans_dpq["submission"])
                pending_dp = {
                    "cap-p@1": {
                        "descriptor": {
                            "capability_version": "cap-p@1",
                            "portable_sha256": method_sha,
                            "plugin": pin_p,
                            "provider_closure": [pin_d, pin_p],
                        }
                    }
                }
                self.assertEqual(
                    v6_recipes.decision_for(conn, ans_dpq["ops"][0], run_id=rid, pending_bindings=pending_dp)["step"],
                    "s1",
                )

                # B) Negative control #1 (Codex exact counterexample!):
                #    Target catalog ALSO installs optional dep O -> atomic_select will load [D, O, P] while saved froze [D, P].
                #    Catalog MUST NOT promise available/execution_granted, and instantiate MUST NOT emit doomed recipe_decision!
                (config_dir / "workflow_packages.json").write_text(
                    json.dumps({"plugins": [dep_d["entry"], opt_o["entry"], prov_p["entry"]], "archived_plugins": []}),
                    encoding="utf-8",
                )
                rows_b = catalog_resources.rows_for_kind(conn, rid, brief_h3, "recipe", (), ())
                row_dp_b = next(r for r in rows_b if r["reference"] == card_dp["reference"])
                self.assertEqual(row_dp_b["status"], "requires_method")
                ann_dp_b = catalog_index._annotate_row_views_and_workflow(
                    dict(row_dp_b, kind="recipe"), "run",
                    can_instantiate_recipe=True, available_tools=frozenset({v6_recipes.INSTANTIATE}), modern=True,
                )
                self.assertFalse(ann_dp_b["execution_granted"])
                with self.assertRaises(ScopeDenied):
                    v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": card_dp["reference"], "digest": card_dp["digest"],
                         "inputs": {"data": mat_ref}, "prefix": "nego", "branch": "local:bnego"},
                    )
                pending_dop = {
                    "cap-p@1": {
                        "descriptor": {
                            "capability_version": "cap-p@1",
                            "portable_sha256": method_sha,
                            "plugin": pin_p,
                            "provider_closure": [pin_d, pin_o, pin_p],
                        }
                    }
                }
                with self.assertRaises(ScopeDenied):
                    v6_recipes.decision_for(
                        conn,
                        {"capability": "cap-p@1", "parameters": {},
                         "recipe_decision": {"recipe": card_dp["reference"], "digest": card_dp["digest"], "step": "s1"}},
                        run_id=rid, pending_bindings=pending_dop,
                    )

                # C) Negative control #2: real dependency D digest drift on selectable option -> requires_method & ScopeDenied!
                row_dold = next(r for r in rows_b if r["reference"] == card_d_old["reference"])
                self.assertEqual(row_dold["status"], "requires_method")
                with self.assertRaises(ScopeDenied):
                    v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": card_d_old["reference"], "digest": card_d_old["digest"],
                         "inputs": {"data": mat_ref}, "prefix": "negd", "branch": "local:bnegd"},
                    )

                # D) Unresolved root-only selectable option (missing on disk AND unregistered cap, ZERO _manifest_for_cap mock!):
                #    Catalog promises preview_only; instantiate(branch="local:bunk") MUST NOT crash with CAPABILITY_NOT_APPROVED,
                #    returns adaptable ops without recipe_decision, flags budget_estimate_unavailable + missing_manifest_capabilities,
                #    and omits submission / minimum_budget_limits (never counts unknown resources as 0)!
                _set_selectable_option(unknown_owner)
                card_unk = _pub("sel-saved-unk@1", {"plugin": unknown_owner, "closure": [unknown_owner, pin_d]})
                rows_d = catalog_resources.rows_for_kind(conn, rid, brief_h3, "recipe", (), ())
                row_unk = next(r for r in rows_d if r["reference"] == card_unk["reference"])
                self.assertEqual(row_unk["status"], "preview_only")
                ans_unk = v6_recipes.instantiate(
                    conn, rid,
                    {"recipe": card_unk["reference"], "digest": card_unk["digest"],
                     "inputs": {"data": mat_ref}, "prefix": "unk", "branch": "local:bunk"},
                )
                self.assertTrue(ans_unk["preview_only"])
                self.assertEqual(ans_unk["provider_equivalence"], "unverified_closure")
                self.assertTrue(ans_unk["ops"])
                self.assertNotIn("recipe_decision", ans_unk["ops"][0])
                self.assertTrue(ans_unk["budget_estimate_unavailable"])
                self.assertEqual(ans_unk["missing_manifest_capabilities"], ["cap-p@1"])
                self.assertNotIn("submission", ans_unk)

    def test_10_t2_legacy_overview_fallback_refuses_unsynced_inventory_change(self):
        """Codex R01 §3: legacy no-semantic_key overview fallback must not cache stale reply under changed unsynced inventory."""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            conf = directory / "config"
            shutil.copytree(gx_config.CONFIG_DIR, conf)
            with patch.object(gx_config, "CONFIG_DIR", conf):
                with patch.object(cli, "run_until_stopped", side_effect=lambda conn, _, rid, timeout: cli.snapshot(conn, rid)), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main([
                        "research", "--state", str(directory / "state"), "--run-key", "t2-inv",
                        "--goal", "Verify legacy overview refuses unsynced inventory drift.",
                    ]), 0)
                with CloseStudy(directory, reopen=True) as s:
                    lead = s.next_actor("run")
                    args = {"kind": "all", "query": "pluviometrie_step8c_unique"}
                    res1 = s.call(lead, "gx_query_catalog", {**args, "pi_method_scope": []}, "open")
                    self.assertEqual(res1["total"], 0)
                    # Convert receipt to legacy format (no semantic_key) and clear catalog.query cache.
                    with store.transaction(s.conn):
                        s.conn.execute(
                            "UPDATE events SET payload_json=json_remove(payload_json,'$.semantic_key') WHERE event_id=?",
                            (res1["survey_event"],),
                        )
                        s.conn.execute("DELETE FROM idempotency WHERE scope='catalog.query'")
                    # Mutate disk inventory WITHOUT calling sync_inventory (so no research.catalog.updated event yet!).
                    assets_path = conf / "research_asset_cards.json"
                    cards = json.loads(assets_path.read_bytes())
                    cards["cards"].append(dict(cards["cards"][0], reference="step8c-unsynced@1", title="Pluviometrie_step8c_unique"))
                    assets_path.write_text(json.dumps(cards), encoding="utf-8")
                    # Re-querying under same context must NOT replay stale total=0 from legacy fallback!
                    res2 = s.call(lead, "gx_query_catalog", args, "after-unsynced-disk-change")
                    self.assertIn("step8c-unsynced@1", [it["reference"] for it in res2["items"]])

    def test_11_t42_on_demand_selectable_resolution_call_counts_empty_single_and_multi_card(self):
        """Codex R02 #1: 0 resolutions on empty catalog; 1 card never touches unrelated methods; multi-card reuses index/root."""
        from gx_core.plugins import static_catalog_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness_root = root / "harness"
            install_root = harness_root / "plugins" / "installed"
            config_dir = root / "config"
            shutil.copytree(gx_config.CONFIG_DIR, config_dir)

            dep_d = _write_plugin_pkg(install_root, pid="org.test.dep-d", version="1.0.0")
            prov_p = _write_plugin_pkg(
                install_root,
                pid="org.test.prov-p",
                version="1.0.0",
                deps=[{"id": "org.test.dep-d", "version": "1.0.0", "optional": False}],
                cap_name="cap-p@1",
            )
            unrel_q = _write_plugin_pkg(install_root, pid="org.test.unrel-q", version="1.0.0", cap_name="cap-q@1")
            (config_dir / "workflow_packages.json").write_text(
                json.dumps({"plugins": [dep_d["entry"], prov_p["entry"], unrel_q["entry"]], "archived_plugins": []}),
                encoding="utf-8",
            )
            pin_d, pin_p, pin_q = dep_d["pin"], prov_p["pin"], unrel_q["pin"]

            conn = store.open_store(root / "perf.db")
            self.addCleanup(conn.close)
            rid = "run-perf-t42"
            method_sha = "4" * 64
            with store.transaction(conn):
                conn.execute(
                    "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,created_at,updated_at) "
                    "VALUES(?,'p-perf','o-perf','ACTIVE','b-perf','{}','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                    (rid,),
                )
            mat_ref = ArtifactService(conn).publish_bytes(
                namespace=rid, kind="run_input", rel_path="in.json",
                data=b'{"v":1}', run_id=rid, media_type="application/json",
            ).artifact_ref
            mat_meta = ArtifactService(conn).describe(mat_ref)

            # Build 40 selectable methods (cap-p@1 + cap-p2@1 sharing prov-p, plus 38 unrelated methods on unrel-q).
            options = [
                {
                    "method": "cap-p@1", "digest": method_sha,
                    "provider": f"{pin_p['id']}@{pin_p['version']}", "provider_digest": pin_p["sha256"],
                },
                {
                    "method": "cap-p2@1", "digest": method_sha,
                    "provider": f"{pin_p['id']}@{pin_p['version']}", "provider_digest": pin_p["sha256"],
                },
            ] + [
                {
                    "method": f"cap-unused-{i}@1", "digest": f"{i:064x}",
                    "provider": f"{pin_q['id']}@{pin_q['version']}", "provider_digest": pin_q["sha256"],
                }
                for i in range(1, 39)
            ]
            inputs_payload = {
                "inputs": {
                    "p0": True,
                    "harness_policy": "gx.harness/3",
                    "capability_catalog": [],
                    "method_scope": {"capability_options": options},
                },
                "files": [{"artifact_ref": mat_ref, "path": "in.json", "sha256": mat_meta["sha256"]}],
            }
            with store.transaction(conn):
                conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inputs_payload), rid))
                conn.execute(
                    "INSERT INTO v6_goals(run_id,goal,goal_version,status,capabilities_json,materials_json,limits_json) "
                    "VALUES(?,'o-perf',1,'OPEN','{}','[]','{}')",
                    (rid,),
                )

            brief_h3 = {"scope": "run", "harness_policy": "gx.harness/3"}
            with patch.object(gx_config, "HARNESS_ROOT", harness_root), \
                    patch.object(gx_config, "CONFIG_DIR", config_dir):
                # 1) Empty recipe catalog with 40 selectable options: ZERO calls to historical_method / load_valid / Catalog!
                with patch.object(capability_views, "historical_method", side_effect=AssertionError("must not query history")), \
                        patch.object(static_catalog_index, "load_valid", side_effect=AssertionError("must not load index")), \
                        patch.object(goal_plugins.Catalog, "current", side_effect=AssertionError("must not scan catalog")):
                    empty_rows = catalog_resources.rows_for_kind(
                        conn, rid, brief_h3, "recipe", (), (), current_reading=True, include_references=False
                    )
                self.assertEqual(empty_rows, [])

                # Publish 3 cards referencing cap-p@1 and cap-p2@1 (both on the SAME root prov-p, old-batch [Q, P, D]).
                def _pub_cap(ref_name: str, cap_name: str):
                    defn = {
                        "schema": "gx.research-recipe/2",
                        "reference": ref_name,
                        "title": ref_name,
                        "inputs": {"data": {"kind": mat_meta["kind"], "media_type": mat_meta.get("media_type")}},
                        "steps": [{
                            "slot": "s1", "capability": cap_name, "method_digest": method_sha,
                            "parameters": {}, "inputs": [{"input": "data"}],
                            "outputs": [{"name": "out", "kind": "job_output"}],
                            "depends_on": [], "question": "q",
                        }],
                        "method_pins": {cap_name: method_sha},
                        "provider_pins": {cap_name: {"plugin": pin_p, "closure": [pin_q, pin_p, pin_d]}},
                    }
                    return v6_recipes.publish(conn, rid, defn, {"s1": {"node_id": "n1"}})

                c1 = _pub_cap("perf-rec-1@1", "cap-p@1")
                _pub_cap("perf-rec-2@1", "cap-p@1")
                _pub_cap("perf-rec-3@1", "cap-p2@1")

                # 2) Multi-card rows_for_kind: NEVER touches the 38 unrelated methods, loads static index AT MOST ONCE,
                #    and reuses root prov-p across cap-p@1 & cap-p2@1 (verified at most once per call)!
                hist_caps = []
                load_calls = []
                orig_hist = capability_views.historical_method
                orig_load = static_catalog_index.load_valid
                with patch.object(capability_views, "historical_method", side_effect=lambda c, r, cap: (hist_caps.append(cap), orig_hist(c, r, cap))[1]), \
                        patch.object(static_catalog_index, "load_valid", side_effect=lambda *a, **kw: (load_calls.append(1), orig_load(*a, **kw))[1]):
                    rows = catalog_resources.rows_for_kind(
                        conn, rid, brief_h3, "recipe", (), (), current_reading=True, include_references=False
                    )
                self.assertEqual(len(rows), 3)
                self.assertTrue(all(r["status"] == "available" for r in rows))
                self.assertEqual(set(hist_caps), {"cap-p@1", "cap-p2@1"})
                self.assertEqual(len(hist_caps), 2)
                self.assertLessEqual(len(load_calls), 1)

                # 3) Single-card instantiate: resolves ONLY cap-p@1 (NOT cap-p2@1, NOT the 38 unused options),
                #    and calls load_valid AT MOST ONCE!
                hist_caps.clear()
                load_calls.clear()
                res_manifest = {
                    "entry": {"argv_template": []},
                    "resources": {"cpu_threads": 1, "memory_gb": 1, "wall_seconds": 60, "gpu_count": 0},
                }
                with patch.object(capability_views, "historical_method", side_effect=lambda c, r, cap: (hist_caps.append(cap), orig_hist(c, r, cap))[1]), \
                        patch.object(static_catalog_index, "load_valid", side_effect=lambda *a, **kw: (load_calls.append(1), orig_load(*a, **kw))[1]), \
                        patch("gx_core.p0.v624_operations._manifest_for_cap", return_value=res_manifest):
                    ans = v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": c1["reference"], "digest": c1["digest"],
                         "inputs": {"data": mat_ref}, "prefix": "p1", "branch": "local:bp1"},
                    )
                self.assertFalse(ans.get("preview_only"))
                self.assertEqual(hist_caps, ["cap-p@1"])
                self.assertLessEqual(len(load_calls), 1)


if __name__ == "__main__":
    unittest.main()
