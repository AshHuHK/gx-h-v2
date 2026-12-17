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


def _trigger_confirmed_delivery_telemetry(study: ResearchStudy, seat) -> dict:
    """Drive the real RootDelivery._try_prepare -> _ack -> _record_delivery_telemetry pipeline for a bound seat."""
    from gx_core.p0 import activity, team_admission, waits

    binding = study.roots._binding(seat.thread)
    assert binding is not None, f"Missing root binding for thread {seat.thread}"
    text = binding["brief"]
    brief_doc = v6_native.brief(binding)
    scope = str(brief_doc.get("scope") or "run")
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
    return matched[0]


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

                    # (d) Attempting to change mode on same run_key fails BOTH _same_goal AND v6_goal.start
                    mutated_rank = {**old_saved_spec, "discovery_ranking_mode": "a2"}
                    mutated_layout = {**old_saved_spec, "discovery_layout_mode": "a3"}
                    self.assertFalse(research._same_goal(old_saved_spec, mutated_rank))
                    self.assertFalse(research._same_goal(old_saved_spec, mutated_layout))
                    with self.assertRaises(VersionImmutable):
                        v6_goal.start(s.conn, mutated_rank, run_key="module-autonomy", current=old_row)
                    with self.assertRaises(VersionImmutable):
                        v6_goal.start(s.conn, mutated_layout, run_key="module-autonomy", current=old_row)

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
                    lead_brief = s.brief(s.lead)
                    lead_cs = lead_brief.get("capability_summary")
                    self.assertIsInstance(lead_cs, dict)
                    lead_tel = _trigger_confirmed_delivery_telemetry(s, s.lead)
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
                    mod_brief = s.brief(m_cat)
                    mod_cs = mod_brief.get("capability_summary")
                    self.assertIsInstance(mod_cs, dict)
                    mod_tel = _trigger_confirmed_delivery_telemetry(s, m_cat)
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

                    # 3) Negative control on a2+a3: Module WITHOUT gx_query_catalog MUST NOT receive capability_summary
                    if arm_name == "a2_a3":
                        op_nocat = s.call(
                            s.lead,
                            "gx_open_module",
                            {
                                "module_id": "ad_hoc",
                                "module_version": "1",
                                "round": 1,
                                "focus": "Read-only artifact check without catalog tool.",
                                "expected_delivery": "Check report",
                                "input_refs": [s.materials[0]],
                                "capabilities": [],
                                "tools": [
                                    "gx_task_context",
                                    "gx_read_artifact",
                                    "gx_submit_module_report",
                                ],
                                "sub_budget": {
                                    "api_calls": 2, "worker_tasks": 2, "job_submissions": 0, "cpu_seconds": 60,
                                },
                                "operation_key": "mod-nocat-neg",
                            },
                            "open-nocat-neg",
                        )
                        m_nocat = s.bind(op_nocat["task_id"])
                        nocat_brief = s.brief(m_nocat)
                        self.assertNotIn("capability_summary", nocat_brief)
                        nocat_tel = _trigger_confirmed_delivery_telemetry(s, m_nocat)
                        self.assertEqual(nocat_tel["status"], "confirmed")
                        self.assertEqual(nocat_tel["fold_state"], "omitted")
                        self.assertEqual(nocat_tel["omit_reason"], "no_capability_summary_in_brief")
                        self.assertEqual(nocat_tel["delivered_method_refs"], [])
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

    def test_03_c4_protocol_prelocked_and_four_zero_hygiene(self):
        """Pre-locked 3-file C4 blind-eval protocol and Four-Zero / zero-drift invariants."""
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
        self.assertEqual(proto["study_blocks"]["pilot_counterfactual"]["total_runs"], 9)
        self.assertFalse(proto["study_blocks"]["pilot_counterfactual"]["preset_workflow"])
        self.assertEqual(proto["first_discriminating_action_rubric"]["wrong_first_then_right"], "FAIL")
        self.assertTrue(proto["first_discriminating_action_rubric"]["no_result_substantive_attempt_consumes_slot"])
        self.assertEqual(
            proto["delivery_timing_contract"]["separate_timestamps"],
            ["t_release", "t_delivered"],
        )
        self.assertEqual(proto["default_mode_promotion_gate"]["promotion_commit_discipline"]["required_commit_split"], 2)

        # run_record.schema.json MUST NOT allow condition labels (prevents accidental unblinding)
        rec_item_props = rec_schema["properties"]["records"]["items"]["properties"]
        self.assertFalse(rec_schema["properties"]["records"]["items"]["additionalProperties"])
        for forbidden in ("arm_id", "discovery_ranking_mode", "discovery_layout_mode"):
            self.assertNotIn(forbidden, rec_item_props)
        # blind_key.schema.json MUST bind exact protocol_sha256
        self.assertIn("protocol_sha256", bkey_schema["required"])

        # Four-Zero + zero-drift checks
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        static_idx = GX_H / "config" / "static_catalog_index.json"
        self.assertEqual(hashlib.sha256(static_idx.read_bytes()).hexdigest(), EXPECTED_STATIC_INDEX_SHA256)
        pyc_plugins = list((GX_H / "plugins").rglob("*.pyc"))
        self.assertEqual(len(pyc_plugins), 0, f"Found .pyc under plugins: {pyc_plugins}")
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")


if __name__ == "__main__":
    unittest.main()
