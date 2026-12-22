"""Step 24 (Phase 12) deterministic tests & Phase 11 offline replays for Tracks A, B (2a/2b/2c), and C (C1/C2)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts.service import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.hostobs.app_server_client import ReceivedMessage
from gx_core.p0 import (
    coordinator,
    harness_policy,
    project_drafts,
    python_transform,
    v6_goal,
    v6_native,
    v62_reports,
    v621_assignment,
    v621_policy,
    v623_exposure,
    workspace,
)
from gx_core.persistence import store
from tests.scripted_read_transport import ConfirmedReads
from tests.test_step10_batch2_stage2c_2a import _WorkspaceRun, _goal_spec, _seal_run


class _ConfirmedResearchStudy(ConfirmedReads, ResearchStudy):
    """Modern v6.2.5 ResearchStudy with scripted positive completion confirmations on read tools."""


def _observe_flag_completion(study, actor, call_id: str, args: dict, *, thread_id: str | None = None, text: str | None = None):
    """Drive the real root_delivery._arrived -> v623_exposure.flag_completed transport hook."""
    if text is None:
        text = study.conn.execute(
            "SELECT result_json FROM p0_root_calls WHERE thread_id=? AND turn_id=? AND call_id=?",
            (actor.thread, actor.turn, call_id),
        ).fetchone()["result_json"]
    item = {
        "type": "dynamicToolCall",
        "id": call_id,
        "tool": "gx_flag_counterevidence",
        "status": "completed",
        "success": True,
        "arguments": args,
        "contentItems": [{"type": "inputText", "text": text}],
    }
    study.roots._observe(
        ReceivedMessage(
            1,
            {
                "method": "item/completed",
                "params": {
                    "threadId": thread_id if thread_id is not None else actor.thread,
                    "turnId": actor.turn,
                    "item": item,
                },
            },
        )
    )


class TestStep24Phase12ParityCloseoutDrafts(unittest.TestCase):
    """Comprehensive deterministic & offline replay verification for Phase 12 Tracks A, B, and C."""

    def test_01_track_a_display_metadata_and_assign_material_parity(self):
        """Track A: unified logical display names for assign-material vs initial inputs + Bio ev=1071/1037 replay."""
        # Pure sanitizer checks
        self.assertEqual(
            ArtifactService.sanitize_display_name("palmer_penguins_2009_adelie.csv"),
            "palmer_penguins_2009_adelie.csv",
        )
        for bad in ("", "   ", ".", "..", "../secret.csv", "a/b.csv", "a\\b.csv", "x\x00.csv", None, 123):
            self.assertIsNone(ArtifactService.sanitize_display_name(bad))
        self.assertEqual(ArtifactService._displayable_source("palmer-lter-2009"), "palmer-lter-2009")
        for bad_src in ("", "/etc/passwd", "dir/file", "a\\b", ".hidden", "x" * 129, None):
            self.assertIsNone(ArtifactService._displayable_source(bad_src))

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "track_a_study"
            with ResearchStudy(work) as s:
                assets = ArtifactService(s.conn)
                # 1) ArtifactService.describe() default return MUST remain untouched!
                d0 = assets.describe(s.materials[0])
                self.assertNotIn("logical_name", d0)
                self.assertNotIn("source_role", d0)

                # 2) Commit an initial resolve decision so assign-material can attach a mid-run CSV (64-hex rel_path!)
                dec1 = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "resolve",
                            "rationale": "Initial decision before mid-run CSV assignment.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "dec-before-assign",
                )
                dec_ref = dec1["decision_ref"]

                csv_path = work / "palmer_penguins_2009_adelie.csv"
                csv_bytes = (
                    "species,island,bill_length_mm,bill_depth_mm,flipper_length_mm,body_mass_g,sex,year\n"
                    "Adelie,Biscoe,39.0,18.5,190,3750,male,2009\n"
                    "Adelie,Biscoe,37.0,17.5,185,3200,female,2009\n"
                ).encode("utf-8")
                csv_path.write_bytes(csv_bytes)
                csv_sha = hashlib.sha256(csv_bytes).hexdigest()
                acq_path = work / "acq.json"
                acq_path.write_text(
                    json.dumps({"source": "palmer-lter-2009-adelie", "sample": "adelie_2009", "data": "penguins_2009"}),
                    encoding="utf-8",
                )
                receipt = v621_assignment.assign(
                    s.conn,
                    s.run_id,
                    after_decision=dec_ref,
                    actor="operator",
                    source="palmer-lter-2009-adelie",
                    path=csv_path,
                    sha256=csv_sha,
                    role="ecology_csv",
                    metadata_path=acq_path,
                    media_type="text/csv",
                )
                assigned_ref = receipt["artifact_ref"]

                # Storage stays content-addressed (64-hex rel_path without .csv), while display_metadata recovers .csv!
                assigned_desc = assets.describe(assigned_ref)
                self.assertEqual(len(assigned_desc["rel_path"]), 64)
                self.assertFalse(assigned_desc["rel_path"].endswith(".csv"))
                dmeta = assets.display_metadata(assigned_ref)
                self.assertEqual(dmeta["logical_name"], "palmer_penguins_2009_adelie.csv")
                self.assertEqual(dmeta["source_role"], "ecology_csv")
                self.assertEqual(dmeta["source"], "palmer-lter-2009-adelie")

                # Second identical-basename assigned material to verify same-basename collision aliasing
                csv_path_dup = work / "dup_dir" / "palmer_penguins_2009_adelie.csv"
                csv_path_dup.parent.mkdir(parents=True)
                dup_bytes = (
                    "species,island,bill_length_mm,bill_depth_mm,flipper_length_mm,body_mass_g,sex,year\n"
                    "Adelie,Dream,40.1,18.8,192,3800,male,2009\n"
                ).encode("utf-8")
                csv_path_dup.write_bytes(dup_bytes)
                acq_dup = work / "acq_dup.json"
                acq_dup.write_text(
                    json.dumps({"source": "palmer-lter-2009-dup", "sample": "adelie_2009_dup", "data": "penguins_2009_dup"}),
                    encoding="utf-8",
                )
                dup_receipt = v621_assignment.assign(
                    s.conn,
                    s.run_id,
                    after_decision=dec_ref,
                    actor="operator",
                    source="palmer-lter-2009-dup",
                    path=csv_path_dup,
                    sha256=hashlib.sha256(dup_bytes).hexdigest(),
                    role="ecology_csv",
                    metadata_path=acq_dup,
                    media_type="text/csv",
                )
                dup_ref = dup_receipt["artifact_ref"]

                # Open fresh Lead turn after assignments
                lead2 = s.next_actor("run")

                # 3) Bio ev=1071 replay: script filtering inp["filename"].endswith(".csv") NOW parses assigned CSV on try 1!
                probe_code = (
                    "import csv, json\n"
                    "from pathlib import Path\n"
                    "assert len(INPUT_BY_NAME) == len(INPUTS), (list(INPUT_BY_NAME), len(INPUTS))\n"
                    "assert INPUT_BY_ROLE == {}, f'provenance role must not auto-bind INPUT_BY_ROLE: {INPUT_BY_ROLE}'\n"
                    "csv_rows = []\n"
                    "for inp in INPUTS:\n"
                    "    if inp['filename'].lower().endswith('.csv'):\n"
                    "        with open(INPUT_BY_NAME[inp['filename']], newline='', encoding='utf-8') as fh:\n"
                    "            csv_rows.extend(list(csv.DictReader(fh)))\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps({\n"
                    "    'inputs': [{k: inp.get(k) for k in ('filename','logical_name','rel_path','role','source','media_type')} for inp in INPUTS],\n"
                    "    'csv_row_count': len(csv_rows),\n"
                    "    'years': sorted({r['year'] for r in csv_rows}),\n"
                    "}))\n"
                )
                out_ref = s.call(
                    lead2,
                    "gx_python_transform",
                    {
                        "inputs": [assigned_ref, dup_ref],
                        "code": probe_code,
                        "output_filename": "parity_check.json",
                    },
                    "track-a-parity",
                )["artifact_ref"]
                parsed = assets.read_json(out_ref)
                self.assertEqual(parsed["csv_row_count"], 3)
                self.assertEqual(parsed["years"], ["2009"])
                self.assertEqual(parsed["inputs"][0]["filename"], "palmer_penguins_2009_adelie.csv")
                self.assertEqual(parsed["inputs"][0]["logical_name"], "palmer_penguins_2009_adelie.csv")
                self.assertEqual(len(parsed["inputs"][0]["rel_path"]), 64)
                self.assertEqual(parsed["inputs"][0]["role"], "ecology_csv")
                self.assertEqual(parsed["inputs"][0]["source"], "palmer-lter-2009-adelie")
                # Duplicate basename aliased cleanly while preserving logical_name & .csv extension!
                self.assertEqual(parsed["inputs"][1]["filename"], "1_palmer_penguins_2009_adelie.csv")
                self.assertEqual(parsed["inputs"][1]["logical_name"], "palmer_penguins_2009_adelie.csv")

                # 4) Separate file recognition from script scientific applicability (Codex Bio ev=1037 3-species check):
                # Now the CSV IS parsed, so a hardcoded 3-species script fails cleanly on missing Gentoo/Chinstrap!
                three_species_code = (
                    "import csv, json\n"
                    "from pathlib import Path\n"
                    "rows = []\n"
                    "for inp in INPUTS:\n"
                    "    if inp['filename'].lower().endswith('.csv'):\n"
                    "        with open(inp['path'], newline='', encoding='utf-8') as fh:\n"
                    "            rows.extend(list(csv.DictReader(fh)))\n"
                    "assert rows, 'CSV must be discovered by .csv filename'\n"
                    "means = {}\n"
                    "for sp in ('Adelie', 'Chinstrap', 'Gentoo'):\n"
                    "    vals = [float(r['body_mass_g']) for r in rows if r['species'] == sp]\n"
                    "    means[sp] = sum(vals) / len(vals)\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps(means))\n"
                )
                with self.assertRaises(SchemaInvalid) as cm_sp:
                    s.call(
                        lead2,
                        "gx_python_transform",
                        {"inputs": [assigned_ref], "code": three_species_code, "output_filename": "three_sp.json"},
                        "track-a-applicability",
                    )
                self.assertEqual(cm_sp.exception.details.get("reason"), "transform_script_failed")
                self.assertIn("ZeroDivisionError", cm_sp.exception.details.get("stderr_excerpt", ""))

    def test_02_track_b_2a_counterevidence_citation_funnel_and_direct_receipt(self):
        """Track B 2a: Astro ev=1670/1687/1688 catch-22 fixed strictly for evidence_refs + direct-Lead confirmation."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "track_b_2a"
            with _ConfirmedResearchStudy(work) as s:
                flag_args = {
                    "summary": "Display filenames in cycle table swapped S01 and S04 labels",
                    "source_refs": [s.materials[0]],
                    "affected_object": "TIC 261136679 cycle inventory",
                }
                # Step 1: Direct Run Lead flags counterevidence (Astro ev=1670) WITHOUT native confirmation yet
                flag_res = s.call(s.lead, "gx_flag_counterevidence", flag_args, "ce-flag-1")
                flag_ref = flag_res["flag_ref"]

                # Bare flagged (unconfirmed) CANNOT be cited in evidence_refs AND STILL blocks closeout as unseen!
                with self.assertRaises(ScopeDenied) as cm_unconf:
                    s.call(
                        s.lead,
                        "gx_close_run",
                        {"conclusion": "Attempt close citing unconfirmed flag.", "evidence_refs": [s.materials[0], flag_ref]},
                        "close-unconf-1",
                    )
                self.assertEqual(cm_unconf.exception.details.get("field"), "evidence_refs[1]")

                with self.assertRaises(StaleRevision) as cm_unseen:
                    s.call(
                        s.lead,
                        "gx_close_run",
                        {"conclusion": "Attempt close omitting unconfirmed flag.", "evidence_refs": [s.materials[0]]},
                        "close-unseen-2",
                    )
                self.assertEqual(cm_unseen.exception.details.get("reason"), "unseen_counterevidence")

                # Negative checks through real root_delivery._arrived hook:
                # (a) child thread / wrong thread MUST NOT record receipt
                _observe_flag_completion(s, s.lead, "ce-flag-1", flag_args, thread_id="child-thread-not-root")
                # (b) tampered contentItems MUST NOT record receipt
                _observe_flag_completion(s, s.lead, "ce-flag-1", flag_args, text=json.dumps({**flag_res, "tampered": True}))
                self.assertEqual(
                    s.conn.execute(
                        "SELECT COUNT(*) FROM events WHERE run_id=? AND kind=?",
                        (s.run_id, v62_reports.COUNTEREVIDENCE_RECEIVED),
                    ).fetchone()[0],
                    0,
                )

                # Unconfirmed direct-Lead flag appears in pending_reads for reconnect reconciliation
                self.assertIn(s.lead.turn, v623_exposure.pending_reads(s.conn, s.run_id, s.lead.thread))

                # Step 2: Confirm native delivery via real root_delivery._arrived hook (eliminates extra self-read!)
                _observe_flag_completion(s, s.lead, "ce-flag-1", flag_args)
                self.assertEqual(
                    s.conn.execute(
                        "SELECT COUNT(*) FROM events WHERE run_id=? AND kind=?",
                        (s.run_id, v62_reports.COUNTEREVIDENCE_RECEIVED),
                    ).fetchone()[0],
                    1,
                )
                self.assertNotIn(s.lead.turn, v623_exposure.pending_reads(s.conn, s.run_id, s.lead.thread))

                # Step 3: Negative controls AFTER confirmation — flag_ref MUST NOT leak into adopt_governing_versions,
                # claim_refs, or gx_python_transform inputs!
                # Codex dual-field test: SAME flag_ref in BOTH evidence_refs AND adopt_governing_versions -> adopt rejects!
                with self.assertRaises(ScopeDenied) as cm_adopt:
                    s.call(
                        s.lead,
                        "gx_decide_revision",
                        {
                            "decision": {
                                "mode": "resolve",
                                "rationale": "Try adopting counterevidence flag as governing version.",
                                "evidence_refs": [s.materials[0], flag_ref],
                                "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": flag_ref}],
                                "ops": [],
                            }
                        },
                        "dec-bad-adopt",
                    )
                self.assertEqual(cm_adopt.exception.details.get("field"), "adopt_governing_versions[0].artifact_ref")

                # claim_refs STILL rejects flag_ref!
                with self.assertRaises(ScopeDenied) as cm_claim:
                    s.call(
                        s.lead,
                        "gx_close_run",
                        {
                            "conclusion": "Try putting flag_ref in claim_refs.",
                            "evidence_refs": [s.materials[0], flag_ref],
                            "claim_refs": [flag_ref],
                        },
                        "close-bad-claim",
                    )
                self.assertEqual(cm_claim.exception.details.get("field"), "ops[0].claim_refs[0]")

                # task_input_refs MUST NOT contain flag_ref (cannot leak into compute inputs)!
                task_row = s.conn.execute("SELECT * FROM v6_decision_tasks WHERE task_id=?", (s.lead.task_id,)).fetchone()
                self.assertNotIn(flag_ref, python_transform.task_input_refs(s.conn, task_row))

                # Step 4: Confirmed gx_close_run citing flag_ref in evidence_refs SUCCEEDS without any self-read!
                closed = s.call(
                    s.lead,
                    "gx_close_run",
                    {
                        "conclusion": "Reconciled display labels and closing cleanly with confirmed flag.",
                        "evidence_refs": [s.materials[0], flag_ref],
                        "unresolved": ["Further follow-up outside supplied sectors."],
                    },
                    "close-ok-confirmed",
                )
                self.assertEqual(closed["task_status"], "ACCEPTED")
                s.advance()
                self.assertEqual(
                    s.conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()["status"],
                    "CLOSED",
                )

    def test_03_track_b_2b_gaps_alignment_and_2c_guidance(self):
        """Track B 2b & 2c: Bio ev=1193 awaiting_review replay via Roots._project_refusal + 3 real gap cases + 2c prompt."""
        # 2c: Pre-submission guidance present on can_close=True, absent on can_close=False
        lead_instr = v6_native._lead_instructions(True)
        self.assertIn("Committing a non-closing revision ends this turn", lead_instr)
        self.assertIn("gx_close_run", lead_instr)
        mod_instr = v6_native._lead_instructions(False)
        self.assertNotIn("gx_close_run", mod_instr)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "track_b_2b"
            with _ConfirmedResearchStudy(
                work,
                spec_updates={"research_effort": "medium", "evidence_policy": v621_policy.VERSION},
            ) as s:
                source = s.materials[0]
                # Open a real module that reports BOTH:
                #   1) an awaiting_review gap (criterion=None)
                #   2) a criterion-bearing gap ("Drift?")
                open_args = s.open_args("gap-inspection", inputs=[source], caps=[], round=1)
                open_args.update(
                    module_id="ad_hoc",
                    focus="Inspect material for unresolved gaps.",
                    expected_delivery="Concise gap report.",
                )
                opened = s.call(s.lead, "gx_open_module", open_args, "gap-inspection")
                worker = s.bind(opened["task_id"])
                s.call(
                    s.lead,
                    "gx_decide_revision",
                    {"decision": {"mode": "resolve", "rationale": "Yield to module.", "evidence_refs": [source], "ops": []}},
                    "yield-to-gap-mod",
                )
                s.call(worker, "gx_read_artifact", {"ref": source, "operation_key": "inspect-gap"}, "inspect-gap")
                crit = [
                    {
                        "question": "Drift?",
                        "data_ref": source,
                        "applicability": "lab bench",
                        "nature": "observed",
                        "measurement_schema": "public.instrument/1",
                        "observable": "/drift",
                        "op": "finite",
                    }
                ]
                s.report(worker, source, gaps=["Unmeasurable external drift?", "Drift?"], gap_criteria=crit)
                lead_after_rep = s.next_actor("run")
                open_gaps = {g["question"]: g["gap_ref"] for g in s.brief(lead_after_rep)["research_progress"]["open_gaps"]}
                gap_awaiting = open_gaps["Unmeasurable external drift?"]
                gap_drift = open_gaps["Drift?"]

                # Yield so we can record a real post-registration primary observation matching "Drift?"
                s.call(
                    lead_after_rep,
                    "gx_decide_revision",
                    {"decision": {"mode": "resolve", "rationale": "Await observation.", "evidence_refs": [source], "ops": []}},
                    "yield-for-obs",
                )
                obs_art = ArtifactService(s.conn).publish_bytes(
                    namespace=s.run_id + "/readings",
                    rel_path="drift_station.json",
                    data=json.dumps({"schema": "public.instrument/1", "drift": 0.25}),
                    kind="instrument_measurement",
                    run_id=s.run_id,
                    actor="operator",
                    origin="INGEST",
                )
                v6_goal.record_observation(
                    s.conn,
                    s.run_id,
                    obs_art.artifact_ref,
                    source="drift-station",
                    acquisition={
                        "source": "drift-station",
                        "acquisition": "drift-station/record-1",
                        "applicability": "lab bench",
                        "data_refs": [source],
                    },
                )
                lead2 = s.next_actor("run")
                obs_ref = obs_art.artifact_ref

                # Produce a same-turn derived_transform (not in frozen visible_refs_json!)
                xform_ref = s.call(
                    lead2,
                    "gx_python_transform",
                    {
                        "inputs": [source],
                        "code": "import json\nfrom pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({'ok': True}))\n",
                        "output_filename": "same_turn.json",
                    },
                    "make-same-turn",
                )["artifact_ref"]

                # Produce & confirm a direct Lead counterevidence flag
                flag_args = {"summary": "Note", "source_refs": [source]}
                flag_ref = s.call(lead2, "gx_flag_counterevidence", flag_args, "ce-for-gap")["flag_ref"]
                _observe_flag_completion(s, lead2, "ce-for-gap", flag_args)

                # 1) Bio ev=1193 end-to-end replay via real gx_decide_revision:
                #    cites [obs_ref, xform_ref] + resolved_gaps=[gap_awaiting]
                #    Previously raised ScopeDenied ("Use gap evidence released into this Lead brief")!
                #    Now passes visibility and raises SchemaInvalid with reason="awaiting_review" & field="resolved_gaps[0]"!
                with self.assertRaises(SchemaInvalid) as cm_aw:
                    s.call(
                        lead2,
                        "gx_decide_revision",
                        {
                            "decision": {
                                "mode": "resolve",
                                "rationale": "Try resolving awaiting_review gap while citing same-turn transform.",
                                "evidence_refs": [obs_ref, xform_ref],
                                "resolved_gaps": [gap_awaiting],
                                "ops": [],
                            }
                        },
                        "dec-awaiting-replay",
                    )
                exc = cm_aw.exception
                self.assertEqual(exc.details.get("reason"), "awaiting_review")
                self.assertEqual(exc.details.get("field"), "resolved_gaps[0]")
                self.assertIn("awaits review", str(exc))
                self.assertIn("unresolved", str(exc))

                # Verify Roots._project_refusal forwards error, reason, and field to the model callback!
                status, projected = s.roots._project_refusal(
                    "gx_decide_revision", exc, exc.code, {"path": "v6_native"}
                )
                self.assertEqual(status, "SCHEMA_INVALID")
                self.assertEqual(projected.get("reason"), "awaiting_review")
                self.assertEqual(projected.get("field"), "resolved_gaps[0]")
                self.assertIn("awaits review", projected.get("error", ""))

                # 2) Codex's 3 real gap cases on criterion-bearing gap ("Drift?"):
                #    (b) Same-turn transform alone -> rejected (no_matching_evidence), CANNOT substitute for primary!
                with self.assertRaises(SchemaInvalid) as cm_only:
                    s.call(
                        lead2,
                        "gx_decide_revision",
                        {
                            "decision": {
                                "mode": "resolve",
                                "rationale": "Only transform ref.",
                                "evidence_refs": [xform_ref],
                                "resolved_gaps": [gap_drift],
                                "ops": [],
                            }
                        },
                        "dec-xform-only",
                    )
                self.assertEqual(cm_only.exception.details["gap_results"][0]["reason"], "no_matching_evidence")

                #    (c) Unauthorized ref in evidence_refs STILL raises ScopeDenied!
                with self.assertRaises(ScopeDenied):
                    s.call(
                        lead2,
                        "gx_decide_revision",
                        {
                            "decision": {
                                "mode": "resolve",
                                "rationale": "Unauthorized ref with resolved_gaps.",
                                "evidence_refs": [obs_ref, "gxa_unauthorized_000000000"],
                                "resolved_gaps": [gap_drift],
                                "ops": [],
                            }
                        },
                        "dec-unauth-gap",
                    )

                #    (a) Valid primary obs_ref + same-turn xform_ref + confirmed flag_ref SUCCEEDS cleanly!
                resolved_res = s.call(
                    lead2,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "resolve",
                            "rationale": "Resolve Drift? with primary observation alongside same-turn transform and confirmed flag.",
                            "evidence_refs": [flag_ref, xform_ref, obs_ref],
                            "resolved_gaps": [gap_drift],
                            "ops": [],
                        }
                    },
                    "dec-mixed-valid-gap",
                )
                self.assertEqual(resolved_res["task_status"], "ACCEPTED")
                self.assertEqual(resolved_res["gap_resolutions"][0]["gap_ref"], gap_drift)
                self.assertEqual(resolved_res["gap_resolutions"][0]["matches"][0]["artifact_ref"], obs_ref)
                self.assertEqual(resolved_res["gap_resolutions"][0]["matches"][0]["value"], 0.25)

    def test_04_track_c_lean_slot_media_types_and_opt_in_draft_detail(self):
        """Track C: compact slot_media_types by default, opt-in allow_source_inspection via real multi-run workspace."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            f_data = root / "primary.json"
            f_data.write_text(json.dumps({"values": [1, 2, 3]}), encoding="utf-8")

            # Study A: produce & seal a real multi-slot transform (JSON + assigned Markdown with logical display name!)
            with _WorkspaceRun(
                root / "run_a",
                state_dir,
                run_key="phase12-track-c-study-a",
                spec=_goal_spec(
                    project="phase12-drafts",
                    input_files=[{"path": str(f_data), "role": "primary"}],
                ),
            ) as s_a:
                dec_a = s_a.call(
                    s_a.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "resolve",
                            "rationale": "Prepare for dictionary assignment.",
                            "evidence_refs": [s_a.materials[0]],
                            "ops": [],
                        }
                    },
                    "a-dec-1",
                )["decision_ref"]
                md_path = root / "DATA_DICTIONARY.md"
                md_bytes = b"# Dictionary\ncol1: measurement\n"
                md_path.write_bytes(md_bytes)
                acq_md = root / "acq_md.json"
                acq_md.write_text(json.dumps({"source": "dict-v1", "sample": "doc", "data": "schema"}), encoding="utf-8")
                md_ref = v621_assignment.assign(
                    s_a.conn,
                    s_a.run_id,
                    after_decision=dec_a,
                    actor="operator",
                    source="dict-v1",
                    path=md_path,
                    sha256=hashlib.sha256(md_bytes).hexdigest(),
                    role="data_dictionary",
                    metadata_path=acq_md,
                    media_type="text/markdown",
                )["artifact_ref"]
                lead_a2 = s_a.next_actor("run")
                src_code = (
                    "import json\nfrom pathlib import Path\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps({'n_inputs': len(INPUTS)}))\n"
                )
                xform_a = s_a.call(
                    lead_a2,
                    "gx_python_transform",
                    {
                        "inputs": [s_a.materials[0], md_ref],
                        "code": src_code,
                        "output_filename": "multi_slot_summary.json",
                        "description": "Two-slot summary over primary data and markdown dictionary.",
                    },
                    "a-xform-multi",
                )["artifact_ref"]
                _seal_run(s_a, [s_a.materials[0], md_ref, xform_a], "a-close")
                draft_doc = project_drafts.export_draft(
                    s_a.conn, s_a.run_id, xform_a, draft_id="study_a_two_slot_v1"
                )
                draft_file = root / "study_a_two_slot_v1.json"
                project_drafts.write_draft_file(draft_doc, draft_file, state_dir)

                # 1) Grant option normalization: omitted == False, True preserved, non-bool rejected, re-normalization idempotent
                base_spec = {"project": "phase12-drafts", "harness_policy": harness_policy.VERSION}
                g_omitted = project_drafts.admit_grants(
                    s_a.conn,
                    {**base_spec, "project_drafts": [{"path": str(draft_file), "sha256": draft_doc["draft_sha256"]}]},
                    verify_live=True,
                )
                g_false = project_drafts.admit_grants(
                    s_a.conn,
                    {
                        **base_spec,
                        "project_drafts": [
                            {"path": str(draft_file), "sha256": draft_doc["draft_sha256"], "allow_source_inspection": False}
                        ],
                    },
                    verify_live=True,
                )
                g_true = project_drafts.admit_grants(
                    s_a.conn,
                    {
                        **base_spec,
                        "project_drafts": [
                            {"path": str(draft_file), "sha256": draft_doc["draft_sha256"], "allow_source_inspection": True}
                        ],
                    },
                    verify_live=True,
                )
                self.assertEqual(g_omitted, g_false)
                self.assertNotIn("allow_source_inspection", g_omitted[0])
                self.assertTrue(g_true[0]["allow_source_inspection"])
                # Idempotent re-normalization on inline record (CLI -> start -> queue -> resume!)
                self.assertEqual(
                    project_drafts.admit_grants(s_a.conn, {**base_spec, "project_drafts": g_true}, verify_live=False),
                    g_true,
                )
                self.assertEqual(
                    project_drafts.admit_grants(s_a.conn, {**base_spec, "project_drafts": g_true}, verify_live=True),
                    g_true,
                )
                with self.assertRaises(SchemaInvalid):
                    project_drafts.admit_grants(
                        s_a.conn,
                        {**base_spec, "project_drafts": [{**draft_doc, "allow_source_inspection": "yes"}]},
                        verify_live=False,
                    )
                # Raw /1 validate_draft STILL rejects allow_source_inspection (schema /1 untouched!)
                with self.assertRaises(SchemaInvalid):
                    project_drafts.validate_draft({**draft_doc, "allow_source_inspection": True})
                # verify_grant ALSO rejects cross-project source run mismatch!
                with self.assertRaises(ScopeDenied) as cm_proj:
                    project_drafts.verify_grant(s_a.conn, draft_doc, target_project="other-project")
                self.assertEqual(cm_proj.exception.details.get("reason"), "draft_project_mismatch")

            # 2) Study B1 (legacy default: allow_source_inspection omitted/False) via REAL cli.start!
            with _WorkspaceRun(
                root / "run_b1",
                state_dir,
                run_key="phase12-track-c-study-b1",
                spec=_goal_spec(
                    project="phase12-drafts",
                    input_files=[{"path": str(f_data), "role": "primary"}],
                    project_drafts_entries=[{"path": str(draft_file), "sha256": draft_doc["draft_sha256"]}],
                ),
            ) as s_b1:
                # Default gx_task_context(): lean slot_media_types ONLY (no example_filename, no source_role, no script!)
                ctx_b1 = s_b1.call(s_b1.lead, "gx_task_context", {}, "b1-ctx-default")
                pd_b1 = ctx_b1["project_drafts"][0]
                self.assertEqual(pd_b1["slot_media_types"], ["application/json", "text/markdown"])
                self.assertNotIn("input_slot_hints", pd_b1)
                self.assertNotIn("script", pd_b1)
                self.assertNotIn("DATA_DICTIONARY.md", json.dumps(pd_b1))

                # Single-draft detail gx_task_context(draft_ref=...): returns ONLY project_draft_detail (no full context!),
                # and WITHOUT allow_source_inspection omits script & input_slot_hints!
                det_b1 = s_b1.call(s_b1.lead, "gx_task_context", {"draft_ref": "study_a_two_slot_v1"}, "b1-ctx-det")
                self.assertEqual(set(det_b1.keys()), {"project_draft_detail"})
                self.assertNotIn("script", det_b1["project_draft_detail"])
                self.assertNotIn("input_slot_hints", det_b1["project_draft_detail"])
                self.assertEqual(det_b1["project_draft_detail"]["slot_media_types"], ["application/json", "text/markdown"])

                # Cannot combine draft_ref with topic pagination arguments
                with self.assertRaises(SchemaInvalid):
                    s_b1.call(
                        s_b1.lead,
                        "gx_task_context",
                        {"draft_ref": "study_a_two_slot_v1", "refresh_topics": True},
                        "b1-bad-mix",
                    )

                # Tampered cached detail containing script on non-authorized grant MUST fail check_live_receipt!
                with self.assertRaises(ScopeDenied) as cm_tamp:
                    project_drafts.check_live_receipt(
                        s_b1.conn,
                        s_b1.run_id,
                        "gx_task_context",
                        {"project_draft_detail": {**det_b1["project_draft_detail"], "script": "leak"}},
                    )
                self.assertEqual(cm_tamp.exception.details.get("reason"), "project_draft_unauthorized")

            # 3) Study B2 (opt-in allow_source_inspection=True) via REAL coordinator.queue_start + drain_starts + resume!
            with _WorkspaceRun(
                root / "run_b2_q",
                state_dir,
                run_key="phase12-track-c-study-b2",
                spec=_goal_spec(
                    project="phase12-drafts",
                    input_files=[{"path": str(f_data), "role": "primary"}],
                    project_drafts_entries=[
                        {"path": str(draft_file), "sha256": draft_doc["draft_sha256"], "allow_source_inspection": True}
                    ],
                ),
            ) as s_b2:
                # Default gx_task_context() stays ultra-lean even when allow_source_inspection=True!
                ctx_b2 = s_b2.call(s_b2.lead, "gx_task_context", {}, "b2-ctx-default")
                self.assertNotIn("script", ctx_b2["project_drafts"][0])
                self.assertNotIn("input_slot_hints", ctx_b2["project_drafts"][0])
                self.assertEqual(ctx_b2["project_drafts"][0]["slot_media_types"], ["application/json", "text/markdown"])

                # Explicit gx_task_context(draft_ref=...) returns ONLY project_draft_detail with Track A hints + verified script!
                det_b2 = s_b2.call(s_b2.lead, "gx_task_context", {"draft_ref": "study_a_two_slot_v1"}, "b2-ctx-det")
                self.assertEqual(set(det_b2.keys()), {"project_draft_detail"})
                d2 = det_b2["project_draft_detail"]
                self.assertTrue(d2["source_inspection_authorized"])
                self.assertEqual(d2["script"], src_code)
                self.assertEqual(len(d2["input_slot_hints"]), 2)
                self.assertEqual(d2["input_slot_hints"][0]["example_filename"], "primary.json")
                self.assertEqual(d2["input_slot_hints"][0]["media_type"], "application/json")
                self.assertEqual(d2["input_slot_hints"][1]["example_filename"], "DATA_DICTIONARY.md")
                self.assertEqual(d2["input_slot_hints"][1]["source_role"], "data_dictionary")
                self.assertEqual(d2["input_slot_hints"][1]["media_type"], "text/markdown")

                # Subagent policy blocks draft_ref on gx_task_context!
                pol = s_b2.roots.subagent_tool_policy("gx_task_context")
                self.assertIn("draft_ref", pol["denied_args"])

                # Queue-start path preserves allow_source_inspection=True cleanly
                q_spec = _goal_spec(
                    project="phase12-drafts",
                    input_files=[{"path": str(f_data), "role": "primary"}],
                    project_drafts_entries=[
                        {"path": str(draft_file), "sha256": draft_doc["draft_sha256"], "allow_source_inspection": True}
                    ],
                )
                queued = coordinator.queue_start(s_b2.conn, "phase12-track-c-queued", q_spec)
                self.assertEqual(queued["status"], "queued_for_active_driver")
                coordinator.drain_starts(s_b2.conn, state_dir)
                q_run = workspace.find_run(s_b2.conn, run_key="phase12-track-c-queued")
                self.assertIsNotNone(q_run)
                q_det = project_drafts.draft_detail(s_b2.conn, q_run["run_id"], "study_a_two_slot_v1")
                self.assertTrue(q_det["project_draft_detail"]["source_inspection_authorized"])
                self.assertEqual(q_det["project_draft_detail"]["script"], src_code)

                # Revocation invalidates BOTH live draft_detail AND cached detail replay in check_live_receipt!
                project_drafts.revoke(
                    s_b2.conn, draft_doc["source_identity_sha256"], target_run_id=s_b2.run_id, reason="audit"
                )
                with self.assertRaises(ScopeDenied) as cm_rev_live:
                    s_b2.call(s_b2.lead, "gx_task_context", {"draft_ref": "study_a_two_slot_v1"}, "b2-ctx-rev")
                self.assertEqual(cm_rev_live.exception.details.get("reason"), "project_draft_revoked")
                with self.assertRaises(ScopeDenied) as cm_rev_cache:
                    project_drafts.check_live_receipt(s_b2.conn, s_b2.run_id, "gx_task_context", det_b2)
                self.assertEqual(cm_rev_cache.exception.details.get("reason"), "project_draft_revoked")

            # Resume reopen check on queued run (reopen=True): allow_source_inspection=True survives resume intact!
            with _WorkspaceRun(root / "run_q_reopen", state_dir, run_key="phase12-track-c-queued", reopen=True) as s_q:
                lead_q = s_q.next_actor("run")
                det_q = s_q.call(lead_q, "gx_task_context", {"draft_ref": "study_a_two_slot_v1"}, "q-reopen-det")
                self.assertTrue(det_q["project_draft_detail"]["source_inspection_authorized"])
                self.assertEqual(det_q["project_draft_detail"]["script"], src_code)

    def test_05_phase12_closed_interval_gx_core_net_loc_record(self):
        """Historical closed-interval record: Phase 12 (d0f2f2c5..a32166c8) gx_core 11 files +343/-39 == +304 LOC."""
        root = Path(__file__).resolve().parents[2]
        out = subprocess.check_output(
            ["git", "--no-optional-locks", "diff", "--numstat", "d0f2f2c5..a32166c8", "--", "gx-h/gx_core"],
            cwd=str(root),
            text=True,
        )
        ins = dels = files = 0
        for ln in out.splitlines():
            a, b, _ = ln.split("\t")
            ins += int(a)
            dels += int(b)
            files += 1
        self.assertEqual((files, ins, dels, ins - dels), (11, 343, 39, 304))


if __name__ == "__main__":
    unittest.main()
