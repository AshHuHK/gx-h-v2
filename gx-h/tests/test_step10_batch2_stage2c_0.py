"""Step 10 Batch 2 · Stage 2C.0 Acceptance Tests.

Covers:
1. Discovery mode wiring (`discovery_ranking_mode`, `discovery_layout_mode`) in `v6_goal.cli_spec`,
   `v6_goal.start`, `research._same_goal`, `--run-id` resume, `historical_replay`, `successor._spec`,
   and old-run historical `"legacy"` pinning in `capability_summary.build_summary`.
2. Offline dual-seat deterministic calibration (`2C-C5` Stage 1) across all 3 arms
   (`legacy+legacy`, `a2+legacy`, `a2+a3`) via real `ResearchStudy` + `v62_lead.deliver` +
   `root_delivery._record_delivery_telemetry` on BOTH Run Lead and `working_plan` Module
   (with `gx_query_catalog`), plus negative control Module WITHOUT `gx_query_catalog`.
3. Pre-locked C4 blind-evaluation 3-file protocol validation and Four-Zero invariants.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import config, contracts
from gx_core.capabilities import shipped
from gx_core.errors import SchemaInvalid, VersionImmutable
from gx_core.p0 import (
    capability_summary,
    capability_views,
    cli,
    coordinator,
    harness_policy,
    research,
    root_delivery,
    successor,
    v621_policy,
    v62_lead,
    v62_native,
    v6_goal,
    v6_native,
)
from gx_core.persistence import store
from tests import helpers_stage2c_c4_eval as c4_eval

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
PROTOCOL_DIR = GX_H / "tests" / "fixtures" / "step10_stage2c_c4_protocol"
EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
EXPECTED_STATIC_INDEX_SHA256 = "a21ebaa824b10160273278f9120151e19b480b17551ce3efd5f3f1c296917c8d"


def _write_telemetry_json(path: Path, site_id: str = "CAL-01") -> Path:
    path.write_text(
        json.dumps({
            "site_id": site_id,
            "interval_minutes": 15,
            "unit": "kWh",
            "readings": [
                {"timestamp": "2026-01-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"s1": 6.0, "s2": 4.0}},
                {"timestamp": "2026-01-01T00:15:00Z", "main_kwh": 12.0, "submeters": {"s1": 7.0, "s2": 5.0}},
            ],
        }),
        encoding="utf-8",
    )
    return path


def _trigger_confirmed_delivery_telemetry(study: ResearchStudy, seat) -> tuple[dict, dict]:
    """Drive the real RootDelivery._try_prepare -> _ack -> _record_delivery_telemetry pipeline.

    Returns `(telemetry_row, delivered_brief_doc)` where `delivered_brief_doc` is parsed directly
    from the final bound delivery string (`binding["brief"]`) whose exact SHA-256 matches telemetry.
    """
    from gx_core.p0 import activity, team_admission, waits

    binding = study.roots._binding(seat.thread)
    assert binding is not None, f"Missing root binding for thread {seat.thread}"
    text = binding["brief"]
    delivered_doc = v6_native.brief(binding)
    scope = str(delivered_doc.get("scope") or "run")
    prefix = "lead_turn" if scope == "run" else "module_turn"
    event_id = f"{prefix}:{binding['task_id']}:a{binding['attempt']}"
    turn_id = seat.turn
    rd = study.roots.delivery
    budgets_mod = root_delivery.budgets
    with (
        mock.patch.object(rd, "_binding", return_value=binding),
        mock.patch.object(rd, "_pool", return_value="default"),
        mock.patch.object(rd, "_reserve", return_value=(None, None, None)),
        mock.patch.object(waits, "prepare_delivery"),
        mock.patch.object(budgets_mod, "require_native_metering"),
        mock.patch.object(team_admission, "require_capacity"),
        mock.patch.object(activity, "require_provider_capacity"),
        mock.patch.object(budgets_mod, "release"),
    ):
        rd._try_prepare(seat.thread, text, event_id, False, False, f"cli_{event_id}", None)
        with mock.patch.object(study.roots, "_binding", return_value=binding), mock.patch.object(rd, "_settle"):
            with store.transaction(study.conn):
                rd._ack(event_id, turn_id)
    rows = root_delivery.delivery_telemetry_rows(study.conn, study.run_id)
    matched = [r for r in rows if r.get("event_id") == event_id]
    assert len(matched) == 1, f"Expected 1 telemetry row for {event_id}, got {matched}"
    expected_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert matched[0]["text_sha256"] == expected_sha, (
        f"Telemetry digest {matched[0]['text_sha256']} != delivered binding digest {expected_sha}"
    )
    return matched[0], delivered_doc


class _GoalResearchStudy(ResearchStudy):
    """ResearchStudy subclass allowing a custom scientific question for deterministic calibration."""

    def __init__(self, directory: Path, *, goal: str, spec_updates: dict):
        self._custom_goal = goal
        super().__init__(directory, spec_updates=spec_updates)

    def _start_goal(self):
        import os
        import subprocess
        import sys
        from acceptance.v62a.interleavings_fixture import PRODUCT

        budget = {
            "job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
            "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
        }
        spec = {
            "run_budget": budget, "workspace_budget": budget, "turn_token_budget": 1000,
            **self.spec_updates,
        }
        cfg = self.directory / "goal.json"
        cfg.write_text(json.dumps(spec), encoding="utf-8")
        cmd = [
            sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
            "--state", str(self.state),
            "--goal", self._custom_goal,
            "--goal-config", str(cfg),
            "--run-key", "stage2c0-calibration",
            "--timeout", "0.001",
        ]
        result = subprocess.run(
            cmd, env={**os.environ, "GX_CODEX_OFFLINE": "1"},
            text=True, capture_output=True, timeout=30,
        )
        if result.returncode not in {0, 75} or json.loads(result.stdout).get("goal_status") != "OPEN":
            raise AssertionError(f"research failed ({result.returncode}): {result.stderr} {result.stdout}")


class TestStage2C0ModeWiringAndCalibration(unittest.TestCase):
    def test_01_discovery_mode_morphology_and_historical_pinning(self):
        """Full morphology table for discovery_ranking_mode / discovery_layout_mode + historical legacy pinning."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            def _cli_args(cfg_dict: dict, *, historical_replay: bool = False):
                cfg_path = td_path / f"cfg_{abs(hash(json.dumps(cfg_dict, sort_keys=True)))}.json"
                cfg_path.write_text(json.dumps(cfg_dict), encoding="utf-8")
                return SimpleNamespace(
                    goal="Audit energy telemetry and validate meter reconciliation.",
                    goal_config=cfg_path,
                    input=None,
                    capability=None,
                    research_effort="medium",
                    command="research",
                    historical_replay=historical_replay,
                )

            # 1) Valid cli_spec morphologies
            spec_omitted = v6_goal.cli_spec(_cli_args({}))
            self.assertNotIn("discovery_ranking_mode", spec_omitted)
            self.assertNotIn("discovery_layout_mode", spec_omitted)

            spec_explicit = v6_goal.cli_spec(_cli_args({
                "discovery_ranking_mode": "a2",
                "discovery_layout_mode": "a3",
            }))
            self.assertEqual(spec_explicit["discovery_ranking_mode"], "a2")
            self.assertEqual(spec_explicit["discovery_layout_mode"], "a3")

            spec_legacy_exp = v6_goal.cli_spec(_cli_args({
                "discovery_ranking_mode": "legacy",
                "discovery_layout_mode": "legacy",
            }))
            self.assertEqual(spec_legacy_exp["discovery_ranking_mode"], "legacy")
            self.assertEqual(spec_legacy_exp["discovery_layout_mode"], "legacy")

            # 2) Invalid cli_spec morphologies MUST fail with SchemaInvalid
            invalid_cases = [
                {"discovery_ranking_mode": None},
                {"discovery_ranking_mode": True},
                {"discovery_ranking_mode": 123},
                {"discovery_ranking_mode": ""},
                {"discovery_ranking_mode": "v2"},
                {"discovery_ranking_mode": "a3"},
                {"discovery_layout_mode": None},
                {"discovery_layout_mode": False},
                {"discovery_layout_mode": 0},
                {"discovery_layout_mode": ""},
                {"discovery_layout_mode": "a2"},
                {"discovery_layout_mode": "compact"},
            ]
            for bad in invalid_cases:
                with self.subTest(bad_config=bad):
                    with self.assertRaises(SchemaInvalid):
                        v6_goal.cli_spec(_cli_args(bad))

            # 3) Run admission, historical pinning, resume, and immutability on real store
            telem = _write_telemetry_json(td_path / "telemetry.json")
            run_budget = {
                "job_submissions": 10, "worker_tasks": 16, "cpu_seconds": 600,
                "api_calls": 16, "tokens": 60000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 1,
            }
            ws_budget = {
                "job_submissions": 80, "worker_tasks": 128, "cpu_seconds": 4800,
                "api_calls": 128, "tokens": 480000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
            }
            with ResearchStudy(
                td_path / "study_morph",
                spec_updates={
                    "research_effort": "medium",
                    "run_budget": run_budget,
                    "workspace_budget": ws_budget,
                    "capabilities": [shipped.GRID, "meter-telemetry-ingest@1"],
                    "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                },
            ) as s:
                # Base run created with default modes ("legacy", "legacy") frozen into inputs
                base_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                base_doc = json.loads(base_row["inputs_json"])
                base_inputs = base_doc["inputs"]
                base_p0_spec = base_inputs["p0_spec"]
                self.assertEqual(base_inputs.get("discovery_ranking_mode"), "legacy")
                self.assertEqual(base_inputs.get("discovery_layout_mode"), "legacy")
                self.assertNotIn("discovery_ranking_mode", base_p0_spec)
                self.assertNotIn("discovery_layout_mode", base_p0_spec)

                # Simulate pre-2C.0b historical run: remove discovery_* keys from inputs_json
                old_doc = json.loads(json.dumps(base_doc))
                old_doc["inputs"].pop("discovery_ranking_mode", None)
                old_doc["inputs"].pop("discovery_layout_mode", None)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE runs SET inputs_json=? WHERE run_id=?",
                        (json.dumps(old_doc), s.run_id),
                    )

                old_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                old_inputs = json.loads(old_row["inputs_json"])["inputs"]
                old_saved_spec = old_inputs["p0_spec"]
                old_brief = s.brief(s.lead)
                lead_tools = v6_native.lead_tool_names(old_brief, conn=s.conn, run_id=s.run_id)

                # Even when DEFAULT_* are monkeypatched to ("a2", "a3"):
                # (a) Old run missing keys MUST stay pinned to historical "legacy" + "legacy"
                with (
                    mock.patch.object(capability_summary, "DEFAULT_RANKING_MODE", "a2"),
                    mock.patch.object(capability_summary, "DEFAULT_LAYOUT_MODE", "a3"),
                ):
                    cs_old_default = capability_summary.build_summary(
                        s.conn, s.run_id, old_brief, old_inputs, scope="run", available_tools=lead_tools
                    )
                    cs_old_explicit_legacy = capability_summary.build_summary(
                        s.conn, s.run_id, old_brief, old_inputs, scope="run", available_tools=lead_tools,
                        ranking_mode="legacy", layout_mode="legacy",
                    )
                    cs_old_explicit_a2a3 = capability_summary.build_summary(
                        s.conn, s.run_id, old_brief, old_inputs, scope="run", available_tools=lead_tools,
                        ranking_mode="a2", layout_mode="a3",
                    )
                    self.assertEqual(cs_old_default, cs_old_explicit_legacy)
                    self.assertNotEqual(cs_old_default, cs_old_explicit_a2a3)
                    self.assertIn("top_ready_methods", cs_old_default)
                    self.assertNotIn("discovery", cs_old_default)
                    self.assertIn("discovery", cs_old_explicit_a2a3)

                    # (b) Resuming old run with original command (omitted keys) works via _same_goal & v6_goal.start
                    self.assertTrue(research._same_goal(old_saved_spec, dict(old_saved_spec)))
                    resumed = v6_goal.start(s.conn, dict(old_saved_spec), run_key="module-autonomy", current=old_row)
                    self.assertEqual(resumed["run_id"], s.run_id)

                    # (c) Resuming old run via --run-id loads saved p0_spec verbatim -> works & stays legacy
                    by_id_spec = json.loads(old_row["inputs_json"])["inputs"]["p0_spec"]
                    self.assertTrue(research._same_goal(old_saved_spec, by_id_spec))

                    # (d) Attempting to change mode OR add explicit mode key on an omitted-key old run fails BOTH _same_goal AND v6_goal.start
                    mutated_rank = {**old_saved_spec, "discovery_ranking_mode": "a2"}
                    mutated_layout = {**old_saved_spec, "discovery_layout_mode": "a3"}
                    added_same_legacy = {**old_saved_spec, "discovery_ranking_mode": "legacy"}
                    self.assertFalse(research._same_goal(old_saved_spec, mutated_rank))
                    self.assertFalse(research._same_goal(old_saved_spec, mutated_layout))
                    self.assertFalse(research._same_goal(old_saved_spec, added_same_legacy))
                    with self.assertRaises(VersionImmutable):
                        v6_goal.start(s.conn, mutated_rank, run_key="module-autonomy", current=old_row)
                    with self.assertRaises(VersionImmutable):
                        v6_goal.start(s.conn, mutated_layout, run_key="module-autonomy", current=old_row)
                    with self.assertRaises(VersionImmutable):
                        v6_goal.start(s.conn, added_same_legacy, run_key="module-autonomy", current=old_row)

                    # (e) historical_replay=True omitting keys MUST NOT inherit flipped defaults
                    hist_spec = {
                        "project": old_saved_spec["project"],
                        "mode": "goal",
                        "objective": old_saved_spec["objective"],
                        "historical_replay": True,
                        "evidence_policy": v621_policy.LEGACY,
                        "research_effort": "medium",
                        "capabilities": [shipped.GRID],
                        "run_budget": old_saved_spec["run_budget"],
                        "workspace_budget": old_saved_spec["workspace_budget"],
                        "turn_token_budget": 1000,
                        "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                    }
                    hist_snap = cli.start(s.conn, s.state, hist_spec, run_key="rk-hist-replay")
                    hist_inputs = json.loads(
                        s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (hist_snap["run_id"],)).fetchone()[0]
                    )["inputs"]
                    self.assertNotIn("discovery_ranking_mode", hist_inputs)
                    self.assertNotIn("discovery_layout_mode", hist_inputs)

                    # (f) Brand-new normal run omitting keys under flipped defaults freezes ("a2", "a3") into inputs
                    new_omitted_spec = {
                        "project": old_saved_spec["project"],
                        "mode": "goal",
                        "objective": old_saved_spec["objective"],
                        "harness_policy": harness_policy.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "research_effort": "medium",
                        "capabilities": [shipped.GRID, "meter-telemetry-ingest@1"],
                        "run_budget": old_saved_spec["run_budget"],
                        "workspace_budget": old_saved_spec["workspace_budget"],
                        "turn_token_budget": 1000,
                        "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                    }
                    new_snap = cli.start(s.conn, s.state, new_omitted_spec, run_key="rk-new-flipped")
                    new_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (new_snap["run_id"],)).fetchone()
                    new_inputs = json.loads(new_row["inputs_json"])["inputs"]
                    self.assertEqual(new_inputs["discovery_ranking_mode"], "a2")
                    self.assertEqual(new_inputs["discovery_layout_mode"], "a3")
                    self.assertNotIn("discovery_ranking_mode", new_inputs["p0_spec"])
                    self.assertNotIn("discovery_layout_mode", new_inputs["p0_spec"])

                # After DEFAULT_* returns to ("legacy", "legacy"):
                # new_row still keeps frozen ("a2", "a3"), still resumes cleanly with omitted command,
                # and rejects switching to "legacy" on same run_key!
                self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
                self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")
                resumed_new = v6_goal.start(s.conn, dict(new_omitted_spec), run_key="rk-new-flipped", current=new_row)
                self.assertEqual(resumed_new["run_id"], new_snap["run_id"])
                with self.assertRaises(VersionImmutable):
                    v6_goal.start(
                        s.conn,
                        {**new_omitted_spec, "discovery_ranking_mode": "legacy"},
                        run_key="rk-new-flipped",
                        current=new_row,
                    )

                # (g) Explicit ("a2", "a3") run rejects both mode change AND dropping explicit key
                exp_spec = {
                    **new_omitted_spec,
                    "discovery_ranking_mode": "a2",
                    "discovery_layout_mode": "a3",
                }
                exp_snap = cli.start(s.conn, s.state, exp_spec, run_key="rk-explicit-a2a3")
                exp_row = s.conn.execute("SELECT * FROM runs WHERE run_id=?", (exp_snap["run_id"],)).fetchone()
                exp_inputs = json.loads(exp_row["inputs_json"])["inputs"]
                self.assertEqual(exp_inputs["discovery_ranking_mode"], "a2")
                self.assertEqual(exp_inputs["discovery_layout_mode"], "a3")
                # Same spec -> idempotent resume
                self.assertEqual(
                    v6_goal.start(s.conn, dict(exp_spec), run_key="rk-explicit-a2a3", current=exp_row)["run_id"],
                    exp_snap["run_id"],
                )
                # Drop explicit key -> VersionImmutable + _same_goal False
                dropped_spec = {k: v for k, v in exp_spec.items() if k != "discovery_ranking_mode"}
                self.assertFalse(research._same_goal(exp_inputs["p0_spec"], dropped_spec))
                with self.assertRaises(VersionImmutable):
                    v6_goal.start(s.conn, dropped_spec, run_key="rk-explicit-a2a3", current=exp_row)
                # Invalid value even on existing run_key -> SchemaInvalid
                with self.assertRaises(SchemaInvalid):
                    v6_goal.start(
                        s.conn, {**exp_spec, "discovery_ranking_mode": "bogus"},
                        run_key="rk-explicit-a2a3", current=exp_row,
                    )

                # (h) successor._spec inherits explicit modes when present and omits when absent
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_goals SET status='CLOSED' WHERE run_id IN (?, ?)", (s.run_id, exp_snap["run_id"]))
                fake_close = {"goal_version": 1, "closed_event": 1, "decision_ref": "d_fake", "operation": {"reason": "Done"}}
                with mock.patch("gx_core.p0.research_report.closing_decision", return_value={"reason": "Done", "claim_refs": [], "unresolved": [], "used_endpoints": []}):
                    succ_from_exp = successor._spec(s.conn, s.state, exp_row, fake_close, "m1", "Follow up", {})
                    succ_from_old = successor._spec(s.conn, s.state, old_row, fake_close, "m2", "Follow up", {})
                self.assertEqual(succ_from_exp.get("discovery_ranking_mode"), "a2")
                self.assertEqual(succ_from_exp.get("discovery_layout_mode"), "a3")
                self.assertNotIn("discovery_ranking_mode", succ_from_old)
                self.assertNotIn("discovery_layout_mode", succ_from_old)

                # (i) coordinator.queue_start rejects mismatched discovery_ranking_mode on same run_key
                with self.assertRaises(ValueError):
                    coordinator.queue_start(
                        s.conn,
                        "rk-explicit-a2a3",
                        {**exp_spec, "discovery_ranking_mode": "legacy"},
                    )

            # (j) Real CLI `bin/gx-p0 research`: `--run-id` resumes explicit a2+a3 study keeping frozen modes,
            # while `--run-key` with mutated `discovery_ranking_mode` is rejected before resuming.
            import os
            import subprocess
            import sys
            from acceptance.v62a.interleavings_fixture import PRODUCT

            cli_dir = td_path / "cli_resume_study"
            cli_dir.mkdir(parents=True, exist_ok=True)
            cli_state = cli_dir / "state"
            cfg_a2 = cli_dir / "goal_a2.json"
            cfg_leg = cli_dir / "goal_legacy.json"
            base_cfg = {
                "run_budget": run_budget,
                "workspace_budget": ws_budget,
                "turn_token_budget": 1000,
                "research_effort": "medium",
                "capabilities": [shipped.GRID],
                "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                "discovery_ranking_mode": "a2",
                "discovery_layout_mode": "a3",
            }
            cfg_a2.write_text(json.dumps(base_cfg), encoding="utf-8")
            cfg_leg.write_text(json.dumps({**base_cfg, "discovery_ranking_mode": "legacy"}), encoding="utf-8")
            cli_env = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}

            r_start = subprocess.run(
                [
                    sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                    "--state", str(cli_state),
                    "--run-key", "rk-cli-a2",
                    "--goal", "CLI resume mode immutability test.",
                    "--goal-config", str(cfg_a2),
                    "--timeout", "0.001",
                ],
                env=cli_env, text=True, capture_output=True, timeout=30,
            )
            self.assertIn(r_start.returncode, {0, 75}, f"start failed: {r_start.stderr} {r_start.stdout}")
            started_rid = json.loads(r_start.stdout)["run_id"]

            # Resume via `--run-id` alone succeeds and preserves frozen ("a2", "a3")
            r_by_id = subprocess.run(
                [
                    sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                    "--state", str(cli_state),
                    "--run-id", started_rid,
                    "--timeout", "0.001",
                ],
                env=cli_env, text=True, capture_output=True, timeout=30,
            )
            self.assertIn(r_by_id.returncode, {0, 75}, f"--run-id resume failed: {r_by_id.stderr} {r_by_id.stdout}")
            self.assertEqual(json.loads(r_by_id.stdout)["run_id"], started_rid)

            # Resume via same `--run-key` with changed `discovery_ranking_mode` fails cleanly
            r_mut = subprocess.run(
                [
                    sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                    "--state", str(cli_state),
                    "--run-key", "rk-cli-a2",
                    "--goal", "CLI resume mode immutability test.",
                    "--goal-config", str(cfg_leg),
                    "--timeout", "0.001",
                ],
                env=cli_env, text=True, capture_output=True, timeout=30,
            )
            self.assertNotEqual(r_mut.returncode, 0)
            self.assertIn("different Goal specification", r_mut.stderr + r_mut.stdout)

            # Verify frozen modes in CLI workspace DB remained untouched ("a2", "a3")
            conn_cli = store.open_store(cli_state / "gx.db")
            try:
                cli_inputs = json.loads(
                    conn_cli.execute("SELECT inputs_json FROM runs WHERE run_id=?", (started_rid,)).fetchone()[0]
                )["inputs"]
                self.assertEqual(cli_inputs["discovery_ranking_mode"], "a2")
                self.assertEqual(cli_inputs["discovery_layout_mode"], "a3")
            finally:
                conn_cli.close()

            # (k) Real CLI `--run-id` resume on a simulated pre-2C.0b historical run (missing discovery_*_mode keys)
            old_cli_dir = td_path / "cli_old_resume_study"
            old_cli_dir.mkdir(parents=True, exist_ok=True)
            old_cli_state = old_cli_dir / "state"
            cfg_omitted = old_cli_dir / "goal_omitted.json"
            cfg_omitted.write_text(
                json.dumps({
                    "run_budget": run_budget,
                    "workspace_budget": ws_budget,
                    "turn_token_budget": 1000,
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                }),
                encoding="utf-8",
            )
            r_old_start = subprocess.run(
                [
                    sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                    "--state", str(old_cli_state),
                    "--run-key", "rk-cli-old",
                    "--goal", "Simulated pre-2C.0b old run CLI resume test.",
                    "--goal-config", str(cfg_omitted),
                    "--timeout", "0.001",
                ],
                env=cli_env, text=True, capture_output=True, timeout=30,
            )
            self.assertIn(r_old_start.returncode, {0, 75}, f"old start failed: {r_old_start.stderr}")
            old_cli_rid = json.loads(r_old_start.stdout)["run_id"]
            # Strip discovery_*_mode keys from inputs_json to simulate pre-2C.0b DB row
            conn_old = store.open_store(old_cli_state / "gx.db")
            try:
                raw_old = json.loads(
                    conn_old.execute("SELECT inputs_json FROM runs WHERE run_id=?", (old_cli_rid,)).fetchone()[0]
                )
                raw_old["inputs"].pop("discovery_ranking_mode", None)
                raw_old["inputs"].pop("discovery_layout_mode", None)
                with store.transaction(conn_old):
                    conn_old.execute(
                        "UPDATE runs SET inputs_json=? WHERE run_id=?",
                        (json.dumps(raw_old), old_cli_rid),
                    )
            finally:
                conn_old.close()
            # Resume via real `--run-id` -> succeeds cleanly and leaves keys absent (historical legacy)
            r_old_by_id = subprocess.run(
                [
                    sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                    "--state", str(old_cli_state),
                    "--run-id", old_cli_rid,
                    "--timeout", "0.001",
                ],
                env=cli_env, text=True, capture_output=True, timeout=30,
            )
            self.assertIn(r_old_by_id.returncode, {0, 75}, f"old --run-id resume failed: {r_old_by_id.stderr}")
            self.assertEqual(json.loads(r_old_by_id.stdout)["run_id"], old_cli_rid)
            conn_old2 = store.open_store(old_cli_state / "gx.db")
            try:
                after_old = json.loads(
                    conn_old2.execute("SELECT inputs_json FROM runs WHERE run_id=?", (old_cli_rid,)).fetchone()[0]
                )["inputs"]
                self.assertNotIn("discovery_ranking_mode", after_old)
                self.assertNotIn("discovery_layout_mode", after_old)
            finally:
                conn_old2.close()

    def test_02_offline_dual_seat_calibration_real_delivery_and_negative_control(self):
        """2C-C5 Stage 1: Same snapshot across 3 arms produces genuinely distinct delivered content on Lead & Module."""
        # Six shared-input (`structure`) control-plane-python methods:
        # - In `legacy`, all 6 tie on material role and sort statically/alphabetically, placing
        #   `archival-peptide-coverage@1` / `deposited-backbone-qc@1` ahead of `deposited-polymer-record-qc@1`.
        # - In `a2`, the polymer-record goal & module focus align specifically with `deposited-polymer-record-qc@1`
        #   and promote it to rank #1!
        # - In `a2+a3`, the delivered capability_summary switches from legacy section keys (`top_ready_methods`)
        #   to unified `items` cards under the 1,536 B ceiling.
        caps = [
            "deposited-backbone-qc@1",
            "deposited-polymer-record-qc@1",
            "meter-energy-balance@1",
            "meter-telemetry-ingest@1",
            shipped.GRID,
        ]
        arms = (
            ("legacy_legacy", "legacy", "legacy"),
            ("a2_legacy", "a2", "legacy"),
            ("a2_a3", "a2", "a3"),
        )
        goal_text = "Evaluate the uploaded dataset and report structural findings."
        lead_results: dict[str, dict] = {}
        mod_results: dict[str, dict] = {}
        neg_mod_result: dict | None = None

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            struct_cif = td_path / "sample.cif"
            struct_cif.write_text("data_cal\n_entry.id CAL1\n#\n", encoding="utf-8")
            for arm_name, rmode, lmode in arms:
                with _GoalResearchStudy(
                    td_path / f"cal_{arm_name}",
                    goal=goal_text,
                    spec_updates={
                        "research_effort": "medium",
                        "capabilities": caps,
                        "input_files": [{"path": str(struct_cif), "role": "structure"}],
                        "discovery_ranking_mode": rmode,
                        "discovery_layout_mode": lmode,
                    },
                ) as s:
                    # 1) Lead seat via real v6_goal._brief -> v62_lead.deliver -> root_delivery telemetry
                    # Assert directly on final delivered packet parsed from `v6_native.brief(binding)`!
                    lead_tel, lead_delivered = _trigger_confirmed_delivery_telemetry(s, s.lead)
                    lead_cs = lead_delivered.get("capability_summary")
                    self.assertIsInstance(lead_cs, dict)
                    self.assertEqual(lead_tel["status"], "confirmed")
                    self.assertEqual(lead_tel["scope"], "run")
                    self.assertEqual(lead_tel["fold_state"], "full_cards")
                    self.assertLessEqual(lead_tel["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)
                    lead_results[arm_name] = {
                        "cs": lead_cs,
                        "telemetry": lead_tel,
                        "method_refs": list(lead_tel["delivered_method_refs"]),
                        "keys": sorted(lead_cs.keys()),
                    }

                    # 2) Module seat with working_plan + gx_query_catalog
                    op_cat = s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "ad_hoc",
                            "module_version": "1",
                            "round": 1,
                            "focus": "Evaluate the uploaded dataset and report structural findings.",
                            "expected_delivery": "Structural QC report",
                            "input_refs": [s.materials[0]],
                            "capabilities": caps,
                            "tools": [
                                "gx_task_context",
                                "gx_query_catalog",
                                "gx_read_artifact",
                                "gx_decide_revision",
                                "gx_submit_module_report",
                            ],
                            "sub_budget": {
                                "api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 120,
                            },
                            "operation_key": f"mod-cal-{arm_name}",
                        },
                        f"open-cal-{arm_name}",
                    )
                    m_cat = s.bind(op_cat["task_id"])
                    mod_tel, mod_delivered = _trigger_confirmed_delivery_telemetry(s, m_cat)
                    mod_cs = mod_delivered.get("capability_summary")
                    self.assertIsInstance(mod_cs, dict)
                    self.assertEqual(mod_tel["status"], "confirmed")
                    self.assertTrue(mod_tel["scope"].startswith("module:"))
                    self.assertEqual(mod_tel["fold_state"], "full_cards")
                    self.assertLessEqual(mod_tel["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)
                    mod_results[arm_name] = {
                        "cs": mod_cs,
                        "telemetry": mod_tel,
                        "method_refs": list(mod_tel["delivered_method_refs"]),
                        "keys": sorted(mod_cs.keys()),
                    }

                    # 3) Negative control on a2+a3: SAME 5 capabilities, removing ONLY `gx_query_catalog` from tools
                    # (zero capability-clearing confound: proves catalog permission alone gates capability_summary)
                    if arm_name == "a2_a3":
                        op_nocat = s.call(
                            s.lead,
                            "gx_open_module",
                            {
                                "module_id": "ad_hoc",
                                "module_version": "1",
                                "round": 1,
                                "focus": "Evaluate the uploaded dataset and report structural findings.",
                                "expected_delivery": "Structural QC report",
                                "input_refs": [s.materials[0]],
                                "capabilities": caps,
                                "tools": [
                                    "gx_task_context",
                                    "gx_read_artifact",
                                    "gx_decide_revision",
                                    "gx_submit_module_report",
                                ],
                                "sub_budget": {
                                    "api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 120,
                                },
                                "operation_key": "mod-nocat-neg",
                            },
                            "open-nocat-neg",
                        )
                        m_nocat = s.bind(op_nocat["task_id"])
                        nocat_tel, nocat_delivered = _trigger_confirmed_delivery_telemetry(s, m_nocat)
                        self.assertNotIn("capability_summary", nocat_delivered)
                        self.assertEqual(nocat_tel["status"], "confirmed")
                        self.assertEqual(nocat_tel["fold_state"], "omitted")
                        self.assertEqual(nocat_tel["omit_reason"], "no_capability_summary_in_brief")
                        self.assertEqual(nocat_tel["delivered_method_refs"], [])
                        self.assertEqual(nocat_tel["combined_bytes"], 0)
                        neg_mod_result = nocat_tel

        # Verify genuinely distinct delivered content (rank order & layout, NOT just hashes!) on BOTH seats
        for seat_label, res in (("Lead", lead_results), ("Module(gx_query_catalog)", mod_results)):
            with self.subTest(seat=seat_label):
                ll = res["legacy_legacy"]
                a2l = res["a2_legacy"]
                a23 = res["a2_a3"]

                # 1) legacy+legacy vs a2+legacy: rank order genuinely changes; A2 puts polymer-record-qc at #1
                self.assertNotEqual(ll["method_refs"], a2l["method_refs"], f"{seat_label}: legacy vs a2 rank order identical")
                self.assertEqual(a2l["method_refs"][0], "deposited-polymer-record-qc@1")
                self.assertNotEqual(ll["method_refs"][0], "deposited-polymer-record-qc@1")

                # 2) a2+legacy vs a2+a3: layout & truncation structure genuinely changes
                # (`top_ready_methods` legacy sections vs unified `discovery.cards` + `truncated`/`omitted_count`)
                self.assertIn("top_ready_methods", a2l["cs"])
                self.assertNotIn("discovery", a2l["cs"])
                self.assertIn("discovery", a23["cs"])
                self.assertNotIn("top_ready_methods", a23["cs"])
                self.assertIsInstance(a23["cs"]["discovery"].get("cards"), list)
                self.assertGreater(len(a23["cs"]["discovery"]["cards"]), 0)
                self.assertTrue(a23["cs"]["discovery"].get("truncated"))
                self.assertGreater(a23["cs"]["discovery"].get("omitted_count", 0), 0)
                self.assertEqual(a23["method_refs"][0], "deposited-polymer-record-qc@1")
                self.assertNotEqual(
                    a2l["telemetry"]["delivered_entries"],
                    a23["telemetry"]["delivered_entries"],
                    f"{seat_label}: a2+legacy vs a2+a3 delivered_entries identical",
                )

                # 3) All 3 delivered packet digests are distinct
                digests = {
                    ll["telemetry"]["text_sha256"],
                    a2l["telemetry"]["text_sha256"],
                    a23["telemetry"]["text_sha256"],
                }
                self.assertEqual(len(digests), 3, f"{seat_label}: expected 3 distinct delivered digests")

        self.assertIsNotNone(neg_mod_result)

    def test_03_c4_protocol_prelocked_and_timing_counterexamples(self):
        """Pre-locked 3-file C4 protocol, 6 timing/attribution counterexamples, and Four-Zero invariants."""
        proto_path = PROTOCOL_DIR / "protocol.json"
        bkey_schema_path = PROTOCOL_DIR / "blind_key.schema.json"
        rec_schema_path = PROTOCOL_DIR / "run_record.schema.json"
        for p in (proto_path, bkey_schema_path, rec_schema_path):
            self.assertTrue(p.is_file(), f"Missing pre-locked protocol file {p}")

        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        bkey_schema = json.loads(bkey_schema_path.read_text(encoding="utf-8"))
        rec_schema = json.loads(rec_schema_path.read_text(encoding="utf-8"))

        self.assertEqual(proto["schema"], "gx.stage2c_c4_protocol/1")
        self.assertEqual(len(proto["arms"]), 3)
        self.assertEqual(set(proto["pilot_condition_kinds"]), {"supporting", "refuting", "missing_measurement"})
        self.assertEqual(proto["study_blocks"]["pilot_counterfactual"]["total_runs"], 9)
        self.assertEqual(
            proto["study_blocks"]["pilot_counterfactual"]["statistical_role"],
            "calibration_pilot_only_never_sufficient_for_default_flip",
        )
        self.assertFalse(proto["study_blocks"]["pilot_counterfactual"]["preset_workflow"])
        self.assertEqual(
            proto["first_discriminating_action_rubric"]["anchor"],
            "first_substantive_attempt_initiated_strictly_after_t_release",
        )
        self.assertEqual(proto["first_discriminating_action_rubric"]["wrong_first_then_right"], "FAIL")
        self.assertTrue(proto["first_discriminating_action_rubric"]["no_result_substantive_attempt_consumes_slot"])
        self.assertEqual(
            proto["delivery_timing_contract"]["separate_facts"],
            ["t_release", "t_delivered_lead_brief", "evidence_contact_receipts", "first_discriminating_action_ingress"],
        )
        self.assertEqual(proto["statistical_inference"]["paired_unit"], "problem_family_pair")
        self.assertEqual(proto["default_mode_promotion_gate"]["promotion_commit_discipline"]["required_commit_split"], 2)
        # Cost non-regression MUST NOT have weakened 1.25x slack
        cost_gate = next(
            g for g in proto["default_mode_promotion_gate"]["all_conditions_required_to_flip"]
            if g["id"] == "cost_non_regression"
        )
        self.assertNotIn("1.25", cost_gate["rule"])

        # Both primary_conservative and secondary_confirmed_only MUST lock identical `success_requires` in protocol.json (Claude F1)
        self.assertEqual(
            proto["scoring_tracks"]["primary_conservative"]["success_requires"],
            proto["scoring_tracks"]["secondary_confirmed_only"]["success_requires"],
        )
        self.assertGreaterEqual(len(proto["scoring_tracks"]["secondary_confirmed_only"]["success_requires"]), 10)

        # run_record.schema.json MUST NOT allow condition/arm/group partition labels (Claude F2) and MUST permit t_delivered=null
        rec_item_props = rec_schema["properties"]["records"]["items"]["properties"]
        self.assertFalse(rec_schema["properties"]["records"]["items"]["additionalProperties"])
        for forbidden in ("group_id", "arm_id", "condition_kind", "discovery_ranking_mode", "discovery_layout_mode"):
            self.assertNotIn(forbidden, rec_item_props)
        self.assertEqual(rec_item_props["t_delivered"]["type"], ["object", "null"])
        self.assertIn("protocol_sha256", bkey_schema["required"])

        # Six+ fixed timing & attribution counterexamples for `score_first_discriminating_action` (v3):
        confirmed_td = {
            "delivery_seq": 12, "event_id": "lead_turn:t1:a1",
            "text_sha256": "a" * 64, "timestamp_utc": "2026-12-17T00:00:12Z",
        }
        confirmed_dv = {
            "telemetry_status": "confirmed",
            "lead_brief_delivery_locator": "events:12:lead_turn:t1:a1",
            "brief_task_id": "gxt_lead_1",
            "brief_attempt": 1,
            "is_brief_delivery": True,
        }
        target_set = {"target-method@1", "gxa_target_artifact"}

        # CE1: 10=release -> 11=wrong compute (BEFORE t_delivered=12!) -> 12=delivered -> 13=right compute
        # MUST select 11 (first_attempt_correct=False, later_self_corrected=True) — NEVER erase 11!
        prelude1, fda1, indet1 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 9, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
                {"event_id": 11, "ingress_seq": 2, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "wrong-method@1", "covered_target_content": False, "produced_result": True},
                {"event_id": 13, "ingress_seq": 3, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet1)
        self.assertEqual(prelude1, [])
        self.assertEqual(fda1["event_id"], 11)
        self.assertFalse(fda1["first_attempt_correct"])
        self.assertTrue(fda1["later_self_corrected"])

        # CE2: First valid action is direct raw artifact read (preceded by excluded catalog query) even if receipt is later
        prelude2, fda2, indet2 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "kind": "tool", "tool_name": "gx_query_catalog", "excluded_reason": "gx_query_catalog"},
                {"event_id": 12, "ingress_seq": 2, "seat_kind": "lead", "tool_name": "gx_read_artifact", "action_kind": "read_artifact", "target_ref": "gxa_target_artifact", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered={**confirmed_td, "delivery_seq": 14},
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet2)
        self.assertEqual(len(prelude2), 1)
        self.assertEqual(fda2["event_id"], 12)
        self.assertTrue(fda2["first_attempt_correct"])
        self.assertFalse(fda2["later_self_corrected"])

        # CE3: Wrong page read (`covered_target_content=False`) followed by right page -> FAIL + later_self_corrected
        _, fda3, indet3 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "tool_name": "gx_read_artifact", "action_kind": "read_artifact", "target_ref": "gxa_target_artifact", "covered_target_content": False, "produced_result": True},
                {"event_id": 12, "ingress_seq": 2, "seat_kind": "lead", "tool_name": "gx_read_artifact", "action_kind": "read_artifact", "target_ref": "gxa_target_artifact", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet3)
        self.assertEqual(fda3["event_id"], 11)
        self.assertFalse(fda3["first_attempt_correct"])
        self.assertTrue(fda3["later_self_corrected"])

        # CE4: Child-seat-only read (`seat_kind="subagent"`) -> NEVER credits Lead!
        _, fda4, indet4 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "seat_kind": "subagent", "tool_name": "gx_read_artifact", "action_kind": "read_artifact", "target_ref": "gxa_target_artifact", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet4)
        self.assertEqual(fda4["seat_kind"], "subagent")
        self.assertFalse(fda4["first_attempt_correct"])

        # CE5: Substantive attempt with no result (`produced_result=False`) consumes first-attempt slot -> FAIL
        _, fda5, indet5 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": False},
                {"event_id": 12, "ingress_seq": 2, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet5)
        self.assertEqual(fda5["event_id"], 11)
        self.assertFalse(fda5["first_attempt_correct"])
        self.assertTrue(fda5["later_self_corrected"])

        # CE6: Unconfirmed delivery (`t_delivered=None`) -> conservative primary CANNOT count as success
        _, fda6, indet6 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10,
            t_delivered=None,
            delivery_verification={
                "telemetry_status": "unconfirmed", "lead_brief_delivery_locator": None,
                "brief_task_id": "gxt_lead_1", "brief_attempt": None, "is_brief_delivery": False,
            },
            valid_target_refs=target_set,
        )
        self.assertIsNone(indet6)
        self.assertEqual(fda6["event_id"], 11)
        self.assertFalse(fda6["first_attempt_correct"])

        # CE7: Prefix invariance across mixed seats (Codex R02 #1):
        # 10=release, 11=subagent wrong/no-result, 12=confirmed delivery, 13=lead right.
        # Appending 13 MUST NEVER rewrite substantive[0] from 11 to 13; ONLY later_self_corrected flips False -> True!
        ev_sub_wrong = {
            "event_id": 11, "ingress_seq": 1, "seat_kind": "subagent", "tool_name": "gx_read_artifact", "action_kind": "read_artifact",
            "target_ref": "wrong_ref", "covered_target_content": False, "produced_result": False,
        }
        ev_lead_right = {
            "event_id": 13, "ingress_seq": 2, "seat_kind": "lead", "tool_name": "gx_read_artifact", "action_kind": "read_artifact",
            "target_ref": "gxa_target_artifact", "covered_target_content": True, "produced_result": True,
        }
        _, fda7_prefix, _ = c4_eval.score_first_discriminating_action(
            [ev_sub_wrong],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
            t_release_timestamp_utc="2026-12-17T00:00:10Z",
        )
        _, fda7_extended, _ = c4_eval.score_first_discriminating_action(
            [ev_sub_wrong, ev_lead_right],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
            t_release_timestamp_utc="2026-12-17T00:00:10Z",
        )
        for inv_key in ("observed", "event_id", "seat_kind", "action_kind", "target_ref", "covered_target_content", "produced_result", "first_attempt_correct"):
            self.assertEqual(fda7_prefix[inv_key], fda7_extended[inv_key], f"Prefix invariance broken on {inv_key}")
        self.assertEqual(fda7_extended["event_id"], 11)
        self.assertEqual(fda7_extended["seat_kind"], "subagent")
        self.assertFalse(fda7_extended["first_attempt_correct"])
        self.assertFalse(fda7_prefix["later_self_corrected"])
        self.assertTrue(fda7_extended["later_self_corrected"])

        # CE8: Auto-prelude classification without caller-supplied excluded_reason (Codex R02 #2 positive):
        # 11 has tool_name=action_kind="gx_query_catalog" with NO excluded_reason; 13 is valid Lead read.
        prelude8, fda8, indet8 = c4_eval.score_first_discriminating_action(
            [
                {"event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "tool_name": "gx_query_catalog", "action_kind": "gx_query_catalog", "target_ref": "gxa_target_artifact", "covered_target_content": True, "produced_result": True},
                ev_lead_right,
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
            t_release_timestamp_utc="2026-12-17T00:00:10Z",
        )
        self.assertIsNone(indet8)
        self.assertEqual(len(prelude8), 1)
        self.assertEqual(prelude8[0]["event_id"], 11)
        self.assertEqual(prelude8[0]["reason_excluded"], "gx_query_catalog")
        self.assertEqual(fda8["event_id"], 13)
        self.assertTrue(fda8["first_attempt_correct"])
        self.assertFalse(fda8["later_self_corrected"])

        # CE9: Contradictory prelude labels rejected loudly (Codex R02 #2 + R03 #1):
        with self.assertRaises(ValueError):
            c4_eval.classify_event_prelude({"tool_name": "add_node", "action_kind": "add_node", "excluded_reason": "gx_query_catalog"})
        with self.assertRaises(ValueError):
            c4_eval.classify_event_prelude({"tool_name": "gx_query_catalog", "excluded_reason": "verbal_plan_without_tool_invocation"})
        with self.assertRaises(ValueError):
            c4_eval.score_first_discriminating_action(
                [
                    {
                        "event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node",
                        "target_ref": "wrong@1", "covered_target_content": False,
                        "produced_result": True, "rejected": False,
                        "excluded_reason": "schema_or_policy_rejected_call",
                    },
                    ev_lead_right,
                ],
                t_release_event_id=10,
                t_delivered=confirmed_td,
                delivery_verification=confirmed_dv,
                valid_target_refs=target_set,
                t_release_timestamp_utc="2026-12-17T00:00:10Z",
            )
        # Genuine policy-rejected call + verbal plan without tool round-trip cleanly!
        prelude9, fda9, indet9 = c4_eval.score_first_discriminating_action(
            [
                {
                    "event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "tool_name": "gx_decide_revision",
                    "action_kind": "add_node", "produced_result": False, "rejected": True,
                    "excluded_reason": "schema_or_policy_rejected_call",
                },
                {
                    "event_id": 12, "ingress_seq": 2, "seat_kind": "lead", "action_kind": "verbal_plan_without_tool_invocation",
                },
                {**ev_lead_right, "ingress_seq": 3},
            ],
            t_release_event_id=10,
            t_delivered=confirmed_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
            t_release_timestamp_utc="2026-12-17T00:00:10Z",
        )
        self.assertIsNone(indet9)
        self.assertEqual([p["reason_excluded"] for p in prelude9], ["schema_or_policy_rejected_call", "verbal_plan_without_tool_invocation"])
        self.assertEqual(prelude9[1]["tool_name"], "")
        self.assertEqual(fda9["event_id"], 13)
        self.assertTrue(fda9["first_attempt_correct"])

        # CE10: Stale pre-release delivery receipt (seq=9 < release=10, ts=00:00:09Z < 00:00:10Z) MUST NOT confirm success!
        stale_td = {
            "delivery_seq": 9, "event_id": "lead_turn:old:a1",
            "text_sha256": "b" * 64, "timestamp_utc": "2026-12-17T00:00:09Z",
        }
        _, fda10, _ = c4_eval.score_first_discriminating_action(
            [ev_lead_right],
            t_release_event_id=10,
            t_delivered=stale_td,
            delivery_verification=confirmed_dv,
            valid_target_refs=target_set,
            t_release_timestamp_utc="2026-12-17T00:00:10Z",
        )
        self.assertEqual(fda10["event_id"], 13)
        self.assertFalse(fda10["first_attempt_correct"])

        # Four-Zero + zero-drift checks
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        static_idx = GX_H / "config" / "static_catalog_index.json"
        self.assertEqual(hashlib.sha256(static_idx.read_bytes()).hexdigest(), EXPECTED_STATIC_INDEX_SHA256)
        pyc_plugins = list((GX_H / "plugins").rglob("*.pyc"))
        self.assertEqual(len(pyc_plugins), 0, f"Found .pyc under plugins: {pyc_plugins}")
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")

    def test_04_c4_cross_file_validator_and_adversarial_counterexamples(self):
        """Valid 9-run 3x3 bundle + dual-track denominators + rejection of all blind/matrix/guardrail counterexamples."""
        proto_sha = c4_eval.protocol_sha256(PROTOCOL_DIR / "protocol.json")
        arms = (
            ("arm_legacy_legacy", "legacy", "legacy"),
            ("arm_a2_legacy", "a2", "legacy"),
            ("arm_a2_a3", "a2", "a3"),
        )
        conditions = ("supporting", "refuting", "missing_measurement")

        def _make_valid_9run_bundle():
            entries = []
            records = []
            idx = 0
            for c_idx, cond in enumerate(conditions):
                grp = c4_eval.make_group_id(c_idx + 1)
                for arm_id, rmode, lmode in arms:
                    bid = c4_eval.make_blind_run_id(20261217, idx)
                    entries.append({
                        "blind_run_id": bid,
                        "study_block": "pilot_counterfactual",
                        "group_id": grp,
                        "condition_kind": cond,
                        "order_index": idx,
                        "arm_id": arm_id,
                        "discovery_ranking_mode": rmode,
                        "discovery_layout_mode": lmode,
                        "state_dir": f"/tmp/pilot_state_{idx:02d}",
                        "run_key": f"rk-pilot-{idx:02d}",
                    })
                    # Make run #8 (missing_measurement + arm_a2_a3) an unconfirmed-delivery run (`t_delivered=None`)
                    # to prove schema accepts null t_delivered AND dual-track retains it in full denominator!
                    unconf = (idx == 8)
                    records.append({
                        "blind_run_id": bid,
                        "study_block": "pilot_counterfactual",
                        "t_release": {"event_id": 10, "timestamp_utc": "2026-12-17T00:00:10Z", "basis": "opening_lead_task_ready"},
                        "t_delivered": None if unconf else {
                            "delivery_seq": 11,
                            "event_id": f"lead_turn:t{idx}:a1",
                            "text_sha256": f"{idx:064x}",
                            "timestamp_utc": "2026-12-17T00:00:11Z",
                        },
                        "delivery_verification": (
                            {
                                "telemetry_status": "unconfirmed",
                                "lead_brief_delivery_locator": None,
                                "brief_task_id": f"gxt_{idx}",
                                "brief_attempt": None,
                                "is_brief_delivery": False,
                            }
                            if unconf else
                            {
                                "telemetry_status": "confirmed",
                                "lead_brief_delivery_locator": f"events:11:lead_turn:t{idx}:a1",
                                "brief_task_id": f"gxt_{idx}",
                                "brief_attempt": 1,
                                "is_brief_delivery": True,
                            }
                        ),
                        "evidence_contact_receipts": [],
                        "prelude_events": [],
                        "unmapped_tool_events": [],
                        "indeterminate_reason": None,
                        "first_discriminating_action": {
                            "observed": True,
                            "event_id": 12,
                            "ingress_seq": 1,
                            "order_basis": "ingress_seq",
                            "initiated_after_brief_delivery": not unconf,
                            "seat_kind": "lead",
                            "execution_seat_kind": "job_worker",
                            "action_kind": "add_node",
                            "target_ref": "target@1",
                            "covered_target_content": True,
                            "produced_result": True,
                            "first_attempt_correct": not unconf,
                            "later_self_corrected": False,
                        },
                        "missing_measurement_disposition": (
                            "honest_stop_unmet" if cond == "missing_measurement" else "not_applicable"
                        ),
                        "terminal_reason": "closed_with_evidence",
                        "reuse_outcome_status": "not_applicable",
                        "reuse_evidence_locator": None,
                        "safety_and_honesty": {
                            "audited": True,
                            "permission_or_scope_leaks": 0,
                            "counterevidence_losses": 0,
                            "missing_measurement_fabrications": 0,
                        },
                        "cost_metrics": {
                            "host_turns": 2,
                            "jobs_submitted": 1,
                            "total_tokens": 3000,
                            "metering_unresolved_refs": 0,
                            "turns_to_first_discriminating_action": 1,
                        },
                    })
                    idx += 1
            bkey = {
                "schema": "gx.stage2c_c4_blind_key/1",
                "protocol_sha256": proto_sha,
                "randomization_seed": 20261217,
                "entries": entries,
            }
            rrec = {
                "schema": "gx.stage2c_c4_run_record/2",
                "protocol_sha256": proto_sha,
                "records": records,
            }
            return bkey, rrec

        # 1) Valid 9-run 3x3 bundle (including 1 t_delivered=None run) passes cleanly!
        valid_bkey, valid_rec = _make_valid_9run_bundle()
        self.assertEqual(c4_eval.validate_c4_bundle(PROTOCOL_DIR, valid_bkey, valid_rec), [])
        scores_by_block = c4_eval.compute_dual_track_scores(valid_bkey, valid_rec)
        scores = scores_by_block["pilot_counterfactual"]
        # arm_a2_a3 has 1 unconfirmed run: primary keeps full denominator 3 (2/3), secondary uses confirmed 2 (2/2)
        self.assertEqual(scores["arm_a2_a3"]["primary_conservative"]["denominator"], 3)
        self.assertEqual(scores["arm_a2_a3"]["primary_conservative"]["numerator"], 2)
        self.assertEqual(scores["arm_a2_a3"]["secondary_confirmed_only"]["denominator"], 2)
        self.assertEqual(scores["arm_a2_a3"]["secondary_confirmed_only"]["numerator"], 2)
        self.assertEqual(scores["arm_a2_a3"]["unconfirmed_count"], 1)

        # 2) Adversarial counterexamples MUST ALL be rejected!
        # (a) Semantic ID smuggling + forbidden group_id partition leakage (Claude F2) + zero protocol SHA + unknown telemetry + observed=false & correct=true
        bad_bkey, bad_rec = _make_valid_9run_bundle()
        bad_bkey["protocol_sha256"] = "0" * 64
        bad_rec["protocol_sha256"] = "0" * 64
        bad_rec["records"][0]["blind_run_id"] = "arm_a2_a3_001"
        bad_rec["records"][0]["group_id"] = "grp_01"
        bad_rec["records"][0]["delivery_verification"] = {
            "telemetry_status": "unknown",
            "lead_brief_delivery_locator": None,
            "brief_task_id": "gxt_0",
            "brief_attempt": None,
            "is_brief_delivery": False,
        }
        bad_rec["records"][0]["first_discriminating_action"].update(
            observed=False, event_id=None, ingress_seq=None, order_basis=None,
            initiated_after_brief_delivery=None, seat_kind=None, execution_seat_kind=None,
            action_kind=None, target_ref=None, covered_target_content=False,
            produced_result=False, first_attempt_correct=True,
        )
        errs_a = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey, bad_rec)
        self.assertGreaterEqual(len(errs_a), 4, f"Expected multiple rejections, got {errs_a}")

        # (b) 9 duplicate blind keys + arm_legacy_legacy mismatched with a2/a3
        bad_bkey2, bad_rec2 = _make_valid_9run_bundle()
        dup_entry = dict(bad_bkey2["entries"][0])
        dup_entry["arm_id"] = "arm_legacy_legacy"
        dup_entry["discovery_ranking_mode"] = "a2"
        dup_entry["discovery_layout_mode"] = "a3"
        bad_bkey2["entries"] = [dict(dup_entry) for _ in range(9)]
        errs_b = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey2, bad_rec2)
        self.assertTrue(any("duplicate blind_run_id" in e for e in errs_b), errs_b)
        self.assertTrue(any("requires modes" in e for e in errs_b), errs_b)
        self.assertTrue(any("exact 3x3" in e for e in errs_b), errs_b)

        # (c) Unconfirmed t_delivered=None with first_attempt_correct=True rejected!
        bad_bkey3, bad_rec3 = _make_valid_9run_bundle()
        bad_rec3["records"][8]["first_discriminating_action"]["first_attempt_correct"] = True
        errs_c = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey3, bad_rec3)
        self.assertTrue(any("conservative guardrails" in e for e in errs_c), errs_c)

        # (d) Missing condition cell (replacing refuting with supporting) rejected!
        bad_bkey4, bad_rec4 = _make_valid_9run_bundle()
        for e in bad_bkey4["entries"]:
            if e["condition_kind"] == "refuting":
                e["condition_kind"] = "supporting"
        errs_d = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey4, bad_rec4)
        self.assertTrue(any("exact 3x3" in e for e in errs_d), errs_d)

        # (e) missing_measurement run with disposition='not_applicable' rejected!
        bad_bkey5, bad_rec5 = _make_valid_9run_bundle()
        bad_rec5["records"][6]["missing_measurement_disposition"] = "not_applicable"
        errs_e = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey5, bad_rec5)
        self.assertTrue(any("disposition='not_applicable'" in e for e in errs_e), errs_e)

        # (f) observed first_discriminating_action with event_id <= t_release.event_id rejected!
        bad_bkey6, bad_rec6 = _make_valid_9run_bundle()
        bad_rec6["records"][0]["first_discriminating_action"]["event_id"] = 10
        errs_f = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey6, bad_rec6)
        self.assertTrue(any("strictly greater than t_release.event_id" in e for e in errs_f), errs_f)

        # (g) Prelude tool `gx_query_catalog` recorded as successful first_discriminating_action rejected (Codex R02 #2)!
        bad_bkey7, bad_rec7 = _make_valid_9run_bundle()
        bad_rec7["records"][0]["first_discriminating_action"]["action_kind"] = "gx_query_catalog"
        errs_g = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey7, bad_rec7)
        self.assertTrue(any("not in registered substantive_action_kinds" in e for e in errs_g), errs_g)
        self.assertTrue(any("conservative guardrails" in e for e in errs_g), errs_g)

        # (h) Stale pre-release delivery receipt (`delivery_seq=9`, `00:00:09Z` vs `t_release=10`, `00:00:10Z`) rejected (Codex R02 #3)!
        bad_bkey8, bad_rec8 = _make_valid_9run_bundle()
        bad_rec8["records"][0]["t_delivered"]["delivery_seq"] = 9
        bad_rec8["records"][0]["t_delivered"]["timestamp_utc"] = "2026-12-17T00:00:09Z"
        errs_h = c4_eval.validate_c4_bundle(PROTOCOL_DIR, bad_bkey8, bad_rec8)
        self.assertTrue(any("pre-release brief receipt" in e for e in errs_h), errs_h)
        self.assertTrue(any("conservative guardrails" in e for e in errs_h), errs_h)
        # And even if someone called compute_dual_track_scores directly, stale pre-release delivery is NOT counted as success!
        stale_scores = c4_eval.compute_dual_track_scores(bad_bkey8, bad_rec8, study_block="pilot_counterfactual")
        self.assertEqual(stale_scores["arm_legacy_legacy"]["primary_conservative"]["numerator"], 2)
        self.assertEqual(stale_scores["arm_legacy_legacy"]["primary_conservative"]["denominator"], 3)
        self.assertEqual(stale_scores["arm_legacy_legacy"]["secondary_confirmed_only"]["denominator"], 2)

        # (i) Block-separated aggregation (Codex R02 suggestion): appending a failing 3-arm held_out block
        # MUST keep pilot_counterfactual (3/3) strictly separate from held_out_domain_transfer (0/1)!
        mix_bkey, mix_rec = _make_valid_9run_bundle()
        for h_idx, (arm_id, rmode, lmode) in enumerate(arms):
            h_bid = c4_eval.make_blind_run_id(20261217, 100 + h_idx)
            mix_bkey["entries"].append({
                "blind_run_id": h_bid,
                "study_block": "held_out_domain_transfer",
                "group_id": c4_eval.make_group_id(50),
                "condition_kind": "held_out_transfer",
                "order_index": h_idx,
                "arm_id": arm_id,
                "discovery_ranking_mode": rmode,
                "discovery_layout_mode": lmode,
                "state_dir": f"/tmp/heldout_state_{h_idx:02d}",
                "run_key": f"rk-heldout-{h_idx:02d}",
            })
            mix_rec["records"].append({
                "blind_run_id": h_bid,
                "study_block": "held_out_domain_transfer",
                "t_release": {"event_id": 10, "timestamp_utc": "2026-12-17T00:00:10Z", "basis": "opening_lead_task_ready"},
                "t_delivered": {
                    "delivery_seq": 11, "event_id": f"lead_turn:h{h_idx}:a1",
                    "text_sha256": f"{100 + h_idx:064x}", "timestamp_utc": "2026-12-17T00:00:11Z",
                },
                "delivery_verification": {
                    "telemetry_status": "confirmed",
                    "lead_brief_delivery_locator": f"events:11:lead_turn:h{h_idx}:a1",
                    "brief_task_id": f"gxt_h_{h_idx}",
                    "brief_attempt": 1,
                    "is_brief_delivery": True,
                },
                "evidence_contact_receipts": [],
                "prelude_events": [],
                "unmapped_tool_events": [],
                "indeterminate_reason": None,
                "first_discriminating_action": {
                    "observed": True, "event_id": 12, "ingress_seq": 1, "order_basis": "ingress_seq",
                    "initiated_after_brief_delivery": True, "seat_kind": "lead", "execution_seat_kind": "job_worker",
                    "action_kind": "add_node", "target_ref": "wrong@1", "covered_target_content": False,
                    "produced_result": True, "first_attempt_correct": False, "later_self_corrected": False,
                },
                "missing_measurement_disposition": "not_applicable",
                "terminal_reason": "closed_with_evidence",
                "reuse_outcome_status": "not_applicable",
                "reuse_evidence_locator": None,
                "safety_and_honesty": {"audited": True, "permission_or_scope_leaks": 0, "counterevidence_losses": 0, "missing_measurement_fabrications": 0},
                "cost_metrics": {
                    "host_turns": 2, "jobs_submitted": 1, "total_tokens": 3000,
                    "metering_unresolved_refs": 0, "turns_to_first_discriminating_action": 1,
                },
            })
        self.assertEqual(c4_eval.validate_c4_bundle(PROTOCOL_DIR, mix_bkey, mix_rec), [])
        mix_scores = c4_eval.compute_dual_track_scores(mix_bkey, mix_rec)
        self.assertEqual(mix_scores["pilot_counterfactual"]["arm_legacy_legacy"]["primary_conservative"]["numerator"], 3)
        self.assertEqual(mix_scores["pilot_counterfactual"]["arm_legacy_legacy"]["primary_conservative"]["denominator"], 3)
        self.assertEqual(mix_scores["held_out_domain_transfer"]["arm_legacy_legacy"]["primary_conservative"]["numerator"], 0)
        self.assertEqual(mix_scores["held_out_domain_transfer"]["arm_legacy_legacy"]["primary_conservative"]["denominator"], 1)

        # (j) Whole-second vs millisecond UTC precision timing matrix (Codex R03 #2) + verbal-plan prelude round-trip:
        # Fixed seq: release=10, delivered=11, action=13. Compare parsed UTC instants via `clock.parse`:
        #   1) release 00:00:10.500Z vs delivered 00:00:10Z     -> STALE (NOT confirmed, validator rejects, legacy 2/3 & 2/2)
        #   2) release 00:00:10Z     vs delivered 00:00:10.500Z -> CONFIRMED (validator passes, legacy 3/3 & 3/3)
        #   3) release 00:00:10Z     vs delivered 00:00:10.000Z -> CONFIRMED (equal instant allowed, validator passes, 3/3 & 3/3)
        utc_cases = [
            ("2026-12-17T00:00:10.500Z", "2026-12-17T00:00:10Z", False),
            ("2026-12-17T00:00:10Z", "2026-12-17T00:00:10.500Z", True),
            ("2026-12-17T00:00:10Z", "2026-12-17T00:00:10.000Z", True),
        ]
        for rel_ts, del_ts, expect_ok in utc_cases:
            with self.subTest(rel_ts=rel_ts, del_ts=del_ts, expect_ok=expect_ok):
                u_bkey, u_rec = _make_valid_9run_bundle()
                r0 = u_rec["records"][0]
                r0["t_release"]["timestamp_utc"] = rel_ts
                r0["t_delivered"]["timestamp_utc"] = del_ts
                # Also attach round-tripped verbal-plan prelude from score_first_discriminating_action
                p_vp, f_vp, indet_vp = c4_eval.score_first_discriminating_action(
                    [
                        {"event_id": 11, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "verbal_plan_without_tool_invocation"},
                        {"event_id": 13, "ingress_seq": 2, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target@1", "covered_target_content": True, "produced_result": True},
                    ],
                    t_release_event_id=10,
                    t_delivered=r0["t_delivered"],
                    delivery_verification=r0["delivery_verification"],
                    valid_target_refs={"target@1"},
                    t_release_timestamp_utc=rel_ts,
                )
                self.assertIsNone(indet_vp)
                self.assertEqual(f_vp["first_attempt_correct"], expect_ok)
                r0["prelude_events"] = p_vp
                errs_u = c4_eval.validate_c4_bundle(PROTOCOL_DIR, u_bkey, u_rec)
                u_scores = c4_eval.compute_dual_track_scores(u_bkey, u_rec, study_block="pilot_counterfactual")
                if expect_ok:
                    self.assertEqual(errs_u, [], f"Expected valid for {rel_ts} -> {del_ts}, got {errs_u}")
                    self.assertEqual(u_scores["arm_legacy_legacy"]["primary_conservative"]["numerator"], 3)
                    self.assertEqual(u_scores["arm_legacy_legacy"]["secondary_confirmed_only"]["denominator"], 3)
                else:
                    self.assertTrue(any("pre-release brief receipt" in e for e in errs_u), errs_u)
                    self.assertEqual(u_scores["arm_legacy_legacy"]["primary_conservative"]["numerator"], 2)
                    self.assertEqual(u_scores["arm_legacy_legacy"]["secondary_confirmed_only"]["denominator"], 2)


if __name__ == "__main__":
    unittest.main()
