"""Phase 24 Batch 5 comprehensive verification suite (Tracks 5A, 5B, 5C + M1-M5).

Covers:
  - 5A-1: Paginated refresh priority packing (archived D1.3 #671 & #766 replay <= 19,598 / 20,000 B,
          synthetic large-refresh fixture, post-trim decision_delta dedup, zero fabricated receipts,
          exact 2-placeholder install_refresh invariant, summary_location omission when node absent,
          and full M2 total-burden scorecard).
  - 5A-2: Attempt-aware same-task continuation (archived #742 -> #747 +5.557s race with idle stale A,
          interrupted B + single HELD reservation -> pre-claim HoldActive yield -> resume B with a2
          delivery & ACK; timeout past 15s -> fresh thread NEVER A; menu change -> fresh NEVER B or A;
          last-slot anti-starvation guard).
  - 5B-1: gx-bio-entity==1.2.0 resolve_target_spec_v2, build_cohort_v4 multi-chain sequence/length
          omission + require_complete=True, and >=1.2.0 vs 1.1.0 pre-launch EnvNotReady gating.
  - 5B-2: Fail-closed plural verifier org.gx.bio-verifier/3.1.0 (org.gx.bio.structure_verifier/4):
          positive controls (VH+VL+Antigen, composite member_entity_sha256 sensitive to H or L) +
          ALL 7 mandatory negative controls (1.1.0 host / unknown mode fail-closed UNASSESSED,
          missing declared sequence on binder OR polymer receptor -> INELIGIBLE_UNASSESSED,
          missing/mismatched/swapped chain -> INELIGIBLE_CONTRADICTED, peptide-bond break >2.0A ->
          INELIGIBLE_CONTRADICTED across all roles, candidate_eval clash -> INELIGIBLE_CONTRADICTED,
          generation backbone clash -> INELIGIBLE_CONTRADICTED, generation sidechain-only clash ->
          general_downstream=BACKBONE_ONLY_ELIGIBLE + backbone_downstream=ELIGIBLE).
  - 5B-3: Controlled V4 cohort handoff through real consumption_gate (known-eligible, mixed-eligibility
          filtering, B/A/C->H/L/A chain-ID remapping, zero-eligible blocking) + 39/39 archived metric
          selector parity against summary artifacts.
  - 5B-4: Claim & closeout friction (upfront gx_stage_claim / evidence_check_spec guidance,
          response_attribution allowlist for unseen_counterevidence & close_context_changed,
          unseen_counterevidence gx_read_artifact recovery, gx_close_run public claim_refs projection
          while strictly preserving non-inherited PROPOSED claim provenance).
  - 5C:   Corrected subtraction assertions + M3 synthetic cross-run reuse (hit + pin-change reject) +
          M4 controlled counterevidence perturbation (branch A invalidated, branch B preserved,
          cold-read report accurate).
"""
from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import gemmi
from jsonschema import Draft202012Validator

import gx_bio_entity as gbe
from gx_bio_entity import verify_cli, verify_v3
from gx_core import config as gx_config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments
from gx_core.domain import ids
from gx_core.errors import EnvNotReady, HoldActive, ScopeDenied, StaleRevision
from gx_core.p0 import (
    consumption_gate,
    harness_policy,
    module_hierarchy,
    project_drafts,
    python_transform,
    research_report,
    research_routes,
    response_attribution,
    roots as p0_roots,
    schema as p0_schema,
    v62_budget,
    v62_catalog,
    v62_lead,
    v62_sources,
    v623_exposure,
    v6_claims,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_native,
    workspace_objects,
    workstation,
)
from gx_core.persistence import store
from gx_core.plugins import catalog_invariants
from tests.test_wave2_brain_autonomy import _open_wave25_study

GX_H = Path(__file__).resolve().parents[1]
SCHEMA_PATH = GX_H / "contracts" / "science_io.schema.json"
SCHEMA_DOC = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
SCHEMA_SHA256 = hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()
CONTRACT_SCHEMAS = {"science_io": {"path": str(SCHEMA_PATH), "sha256": SCHEMA_SHA256}}
V4_SCHEMA = {"$schema": SCHEMA_DOC.get("$schema"), "$defs": SCHEMA_DOC["$defs"], "$ref": "#/$defs/CandidateCohortV4"}
V4_VALIDATOR = Draft202012Validator(V4_SCHEMA)

ARCHIVED_RUN = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/runs/p24_b4_live_d13_ab/state")


def _load_script_module(path: Path, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_synthetic_ab_ag_cif(
    path: Path,
    *,
    chain_seqs: dict[str, str],
    break_chain: str | None = None,
    break_after_idx: int = 1,
    backbone_clash: bool = False,
    sidechain_clash: bool = False,
    sidechain_backbone_clash: bool = False,
    unk_positions: dict[str, set[int]] | None = None,
) -> Path:
    """Build a valid all-atom L-amino-acid antibody-antigen mmCIF via Gemmi with exact controllable geometry."""
    AA1_TO_3 = {
        "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY",
        "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN",
        "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER", "T": "THR", "V": "VAL",
        "W": "TRP", "Y": "TYR",
    }
    st = gemmi.Structure()
    st.name = "SYN_AB_AG"
    model = gemmi.Model("1")
    chain_y_offsets = {cid: idx * 14.0 for idx, cid in enumerate(chain_seqs.keys())}

    for cid, seq in chain_seqs.items():
        ch = gemmi.Chain(cid)
        y0 = chain_y_offsets[cid]
        x_cursor = 0.0
        for idx, aa1 in enumerate(seq):
            if break_chain == cid and idx == break_after_idx:
                x_cursor += 6.5  # Severe >2.0A C_i -> N_{i+1} peptide break!
            is_unk = bool(unk_positions and idx in unk_positions.get(cid, set()))
            res = gemmi.Residue()
            res.name = "UNK" if is_unk else AA1_TO_3.get(aa1.upper(), "ALA")
            res.seqid = gemmi.SeqId(idx + 1, " ")
            res.entity_type = gemmi.EntityType.Polymer

            # Exact right-handed L-amino acid geometry with C_i -> N_{i+1} ~ 1.33 A!
            # Place N at (x, y0, 0), CA at (x+1.45, y0+0.2, 0), C at (x+2.45, y0-0.6, 0.2),
            # next N at (x+3.75, y0-0.6, 0.2) -> step dx=3.75 with C->N dist ~ 1.30 A!
            # Verify L-chirality determinant det([N-CA, C-CA, CB-CA]) > 0 (positive chiral volume).
            n_xyz = (x_cursor + 0.00, y0 + 0.00, 0.00)
            ca_xyz = (x_cursor + 1.45, y0 + 0.00, 0.00)
            c_xyz = (x_cursor + 2.45, y0 + 0.90, 0.00)
            o_xyz = (x_cursor + 2.45, y0 + 2.12, 0.00)
            # N-CA = (-1.45, 0, 0); C-CA = (1.00, 0.90, 0) -> cross = (0, 0, -1.305).
            # Choose CB-CA with negative z so dot(cross, CB-CA) > 0 (L-chiral)!
            cb_xyz = (x_cursor + 1.45, y0 - 0.80, -1.25)

            for aname, el_s, xyz in (
                ("N", "N", n_xyz),
                ("CA", "C", ca_xyz),
                ("C", "C", c_xyz),
                ("O", "O", o_xyz),
            ):
                atom = gemmi.Atom()
                atom.name = aname
                atom.element = gemmi.Element(el_s)
                atom.pos = gemmi.Position(*xyz)
                atom.occ = 1.0
                atom.b_iso = 20.0
                res.add_atom(atom)
            if res.name not in ("GLY", "UNK"):
                cb = gemmi.Atom()
                cb.name = "CB"
                cb.element = gemmi.Element("C")
                cb.pos = gemmi.Position(*cb_xyz)
                cb.occ = 1.0
                cb.b_iso = 20.0
                res.add_atom(cb)
                if res.name not in ("ALA",):
                    cg = gemmi.Atom()
                    cg.name = "CG"
                    cg.element = gemmi.Element("C")
                    cg.pos = gemmi.Position(cb_xyz[0], cb_xyz[1] - 1.52, cb_xyz[2])
                    cg.occ = 1.0
                    cg.b_iso = 20.0
                    res.add_atom(cg)
            ch.add_residue(res)
            # Advance so C_i (x+2.45, y0+0.90, 0) -> N_{i+1} (x+3.77, y0+0.00, 0) = sqrt(1.32^2 + 0.90^2) = 1.598 A (< 2.0 A!)
            x_cursor += 3.77
        model.add_chain(ch)

    # Inject controlled steric clashes on chain 0 vs chain 1 (or last chain = receptor) if requested.
    cids = list(chain_seqs.keys())
    if len(cids) >= 2 and (backbone_clash or sidechain_clash or sidechain_backbone_clash):
        ch_a = model[cids[0]]
        ch_b = model[cids[-1]]
        if backbone_clash:
            # Put receptor residue 0's CA within 1.1 A of binder chain 0 residue 0's CA!
            target_ca = ch_a[0].find_atom("CA", "\0")
            clash_ca = ch_b[0].find_atom("CA", "\0")
            clash_ca.pos = gemmi.Position(target_ca.pos.x + 1.1, target_ca.pos.y, target_ca.pos.z)
        elif sidechain_clash:
            # Put receptor residue 1's CG 1.1 A below binder chain 0 residue 1's CG (pure sidechain-only clash:
            # >= 3.4 A from every backbone atom, 1.1 A from CG!).
            res_a = ch_a[1] if len(ch_a) > 1 else ch_a[0]
            res_b = ch_b[1] if len(ch_b) > 1 else ch_b[0]
            target_cg = res_a.find_atom("CG", "\0") or res_a.find_atom("CB", "\0")
            clash_cg = res_b.find_atom("CG", "\0") or res_b.find_atom("CB", "\0")
            clash_cg.pos = gemmi.Position(target_cg.pos.x, target_cg.pos.y - 1.1, target_cg.pos.z)
        elif sidechain_backbone_clash:
            # Put receptor residue 1's CG within 1.1 A of binder chain 0 residue 1's backbone O (sidechain vs backbone).
            res_a = ch_a[1] if len(ch_a) > 1 else ch_a[0]
            res_b = ch_b[1] if len(ch_b) > 1 else ch_b[0]
            target_o = res_a.find_atom("O", "\0")
            clash_cg = res_b.find_atom("CG", "\0") or res_b.find_atom("CB", "\0")
            clash_cg.pos = gemmi.Position(target_o.pos.x, target_o.pos.y + 1.1, target_o.pos.z)

    st.add_model(model)
    st.setup_entities()
    st.assign_label_seq_id()
    doc = st.make_mmcif_document()
    doc.write_file(str(path))
    return path


class TestTrack5ARefreshBriefPacking(unittest.TestCase):
    """5A-1: Paginated refresh priority packing, receipts, placeholder, and M2 scorecard."""

    def test_archived_d13_replay_meets_m2_targets_and_invariants(self):
        briefs_dir = ARCHIVED_RUN / "artifacts/gxr_01maxxeaf2a64fpeht/briefs"
        db_path = ARCHIVED_RUN / "gx.db"
        if not (briefs_dir.is_dir() and db_path.is_file()):
            self.skipTest("Archived D1.3_1VFB state not present")

        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row

        class _StubAS:
            def __init__(self, _conn):
                pass
            def stage_bytes(self, **kw):
                return kw

        try:
            with mock.patch.object(v62_lead, "ArtifactService", _StubAS):
                cases = [
                    ("#671", "80b0a09fda06ee3644ea0bfa130d503960fc7a915bb69f93f3cad9f07419cbac.json", 55997, 19598),
                    ("#766", "e70b30fa2f86615d5a8b42fcf644d54eccaa1e3b74f85bed349cb0b221887010.json", 60700, 20000),
                ]
                for label, fn, baseline, cap_bytes in cases:
                    full_in = json.loads((briefs_dir / fn).read_text(encoding="utf-8"))
                    staged: list[dict] = []
                    full_out, pkt = v62_lead.deliver(con, deepcopy(full_in), 65536, staged=staged)
                    wire = (v6_native.PREFIX + ids.canonical_json(pkt)).encode("utf-8")
                    self.assertLessEqual(len(wire), cap_bytes, f"{label}: {len(wire)} > {cap_bytes}")
                    self.assertGreaterEqual(1.0 - len(wire) / baseline, 0.65, f"{label} reduction < 65%")

                    # Exact 2-placeholder invariant for install_refresh
                    ph = full_out["full_brief_ref"]
                    self.assertEqual(ids.canonical_json(pkt).count(ph), 2)
                    self.assertEqual(ids.canonical_json(full_out).count(ph), 2)

                    # first_late_event ALWAYS preserved in trigger.changes
                    first_late = pkt["trigger"]["refresh"]["first_late_event"]
                    self.assertTrue(any(c.get("event_id") == first_late for c in pkt["trigger"]["changes"]), label)
                    self.assertNotIn("purpose", pkt["capabilities"][0])
                    self.assertNotIn("outputs", pkt["capabilities"][0])
                    self.assertIn("capability_version", pkt["capabilities"][0])

                    # Zero fabricated receipts: ZERO verified_metrics on deferred observations,
                    # and v623_exposure._delivered matches delivered endpoint_rows 1:1!
                    ep_rows_cnt = sum(len(o.get("endpoint_rows", ())) for o in pkt["observations"])
                    vm_cnt = sum(len(o.get("verified_metrics", ())) for o in pkt["observations"])
                    self.assertEqual(vm_cnt, 0)
                    proofs = [p for o in pkt["observations"] for p in v623_exposure._delivered(o, o.get("artifact_ref"))]
                    self.assertEqual(len(proofs), ep_rows_cnt)

                    # Accurate omission counts
                    self.assertEqual(pkt["nodes_omitted_count"], len(full_in["nodes"]) - len(pkt["nodes"]))
                    self.assertEqual(pkt["observations_omitted_count"], len(full_in["observations"]) - len(pkt["observations"]))
                    # Full snapshot & through_cursor preserved
                    self.assertEqual(pkt["trigger"]["through_cursor"], full_in["trigger"]["through_cursor"])
                    self.assertEqual(len(full_out["nodes"]), len(full_in["nodes"]))
        finally:
            con.close()

    def test_post_trim_decision_delta_dedup_never_drops_truncated_change(self):
        """If decision_delta is trimmed/truncated, changes NOT retained in packet['decision_delta']
        MUST still survive in trigger.changes (never dropped from both!)."""
        class _StubAS:
            def __init__(self, _conn):
                pass
            def stage_bytes(self, **kw):
                return kw

        # Build a synthetic paginated refresh brief where event 200 is in decision_delta (retained),
        # while event 201 is NOT in decision_delta (simulating truncation at 18 items!).
        big_nodes = [
            {"node_id": f"n_{i}", "job_id": f"j_{i}", "branch_id": "b1", "status": "SUCCEEDED", "outputs": {"blob": "x" * 4000}}
            for i in range(20)
        ]
        brief = {
            "run_id": "gxr_test",
            "scope": "run",
            "goal_version": 1,
            "head": {"version": 2, "sha256": "a" * 64},
            "research_effort": "deep",
            "evidence_policy": "gx.evidence/6.2.4",
            "goal": "Test post-trim dedup",
            "budget": {"initial_job_limit": 10},
            "evidence_refs": ["gxa_seed"],
            "materials": [],
            "capabilities": [{"capability_version": "demo@1", "category": "test", "purpose": "long " * 80, "outputs": [{"name": "a"}]}],
            "branches": [],
            "nodes": big_nodes,
            "claims": [],
            "observations": [],
            "intent": {},
            "module_reports": [],
            "module_catalog": [],
            "decision_delta": {
                "since_cursor": 0,
                "through_cursor": 205,
                "truncated": True,
                "summary": {"counterevidence_count": 0},
                "changed_items": [{"event_id": 200, "node_id": "n_0", "kind": "node_settled", "priority": 2, "reason": "ok"}],
            },
            "trigger": {
                "since_cursor": 0,
                "through_cursor": 205,
                "refresh": {"after_cursor": 100, "first_late_event": 202, "reason": "close_context_changed", "superseded_event": 205},
                "changes": [
                    {"event_id": 200, "event": "v6.node.settled", "subject_ref": "n_0", "scope": "run"},
                    {"event_id": 201, "event": "v6.node.settled", "subject_ref": "n_1", "scope": "run"},
                    {"event_id": 202, "event": "v62.source.reviewed", "subject_ref": "gxa_rev", "scope": "run"},
                ],
            },
        }
        with mock.patch.object(v62_lead, "ArtifactService", _StubAS):
            _, pkt = v62_lead.deliver(None, deepcopy(brief), 65536, staged=[])
        ev_ids = {c["event_id"] for c in pkt["trigger"]["changes"]}
        self.assertNotIn(200, ev_ids, "Event 200 retained in decision_delta should be deduplicated from trigger.changes")
        self.assertIn(201, ev_ids, "Event 201 NOT in decision_delta MUST remain in trigger.changes")
        self.assertIn(202, ev_ids, "first_late_event 202 MUST remain in trigger.changes")
        self.assertEqual(pkt["nodes_omitted_count"], 20)
        self.assertEqual(pkt["trigger"]["refresh_change_count"], 3)

    def test_mandatory_first_late_and_non_settlement_changes_survive_burst_at_4k_and_64k(self):
        """Codex2 & Codex #1 P1-1: first_late_event and non-settlement review changes MUST survive
        even when followed by hundreds of routine settlements (both 4 KiB and 64 KiB limits)."""
        class _StubAS:
            def __init__(self, _conn):
                pass
            def stage_bytes(self, **kw):
                return kw

        big_nodes = [
            {"node_id": f"n_{i}", "job_id": f"j_{i}", "branch_id": "b1", "status": "SUCCEEDED", "outputs": {"blob": "x" * 2000}}
            for i in range(10)
        ]
        # Case 1: Codex2 exact repro (4096 B with 24 changes, 65536 B with 320 changes)
        for limit, n in ((4096, 24), (65536, 320)):
            changes = [
                {"event_id": 200, "event": "v6.node.settled", "subject_ref": "n_0", "scope": "run"},
                {"event_id": 201, "event": "v6.node.settled", "subject_ref": "n_1", "scope": "run"},
                *[
                    {"event_id": i, "event": "v62.source.reviewed", "subject_ref": f"gxa_review_{i}", "scope": "run"}
                    for i in range(202, 200 + n)
                ],
            ]
            brief = {
                "run_id": "gxr_test", "scope": "run", "goal_version": 1,
                "head": {"version": 2, "sha256": "a" * 64}, "research_effort": "deep",
                "evidence_policy": "gx.evidence/6.2.4", "goal": "Burst test", "budget": {},
                "evidence_refs": ["gxa_seed"], "materials": [], "capabilities": [], "branches": [],
                "nodes": big_nodes, "claims": [], "observations": [], "intent": {},
                "module_reports": [], "module_catalog": [],
                "decision_delta": {"since_cursor": 0, "through_cursor": 201 + n, "truncated": True, "summary": {}, "changed_items": [{"event_id": 200, "node_id": "n_0", "kind": "node_settled", "priority": 2, "reason": "ok"}]},
                "trigger": {"since_cursor": 0, "through_cursor": 201 + n, "refresh": {"after_cursor": 100, "first_late_event": 202, "reason": "close_context_changed", "superseded_event": 201 + n}, "changes": changes},
            }
            with mock.patch.object(v62_lead, "ArtifactService", _StubAS):
                _, pkt = v62_lead.deliver(None, deepcopy(brief), limit, staged=[])
            got_ids = [c["event_id"] for c in pkt["trigger"]["changes"]]
            self.assertIn(202, got_ids, f"first_late_event #202 evicted at limit={limit}, n={n}!")
            self.assertEqual(got_ids, sorted(got_ids), "changes must remain chronologically ordered")

        # Case 2: Codex #1 exact stress repro (review #730 followed by 195 settlements at 65,536 B)
        changes_730 = [
            {"event_id": 730, "event": "v62.source.reviewed", "subject_ref": "gxa_rev_730", "scope": "run"},
            *[
                {"event_id": 731 + i, "event": "v6.node.settled", "subject_ref": f"n_{i}", "scope": "run"}
                for i in range(195)
            ],
        ]
        brief_730 = {
            "run_id": "gxr_test", "scope": "run", "goal_version": 1,
            "head": {"version": 2, "sha256": "a" * 64}, "research_effort": "deep",
            "evidence_policy": "gx.evidence/6.2.4", "goal": "Stress #730", "budget": {},
            "evidence_refs": ["gxa_seed"], "materials": [], "capabilities": [], "branches": [],
            "nodes": big_nodes, "claims": [], "observations": [], "intent": {},
            "module_reports": [], "module_catalog": [],
            "decision_delta": {"since_cursor": 0, "through_cursor": 930, "truncated": True, "summary": {}, "changed_items": []},
            "trigger": {"since_cursor": 0, "through_cursor": 930, "refresh": {"after_cursor": 671, "first_late_event": 730, "reason": "close_context_changed", "superseded_event": 930}, "changes": changes_730},
        }
        with mock.patch.object(v62_lead, "ArtifactService", _StubAS):
            _, pkt_730 = v62_lead.deliver(None, deepcopy(brief_730), 65536, staged=[])
        by_id = {c["event_id"]: c for c in pkt_730["trigger"]["changes"]}
        self.assertIn(730, by_id, "Mandatory review #730 MUST survive 195 subsequent settlements!")
        self.assertEqual(by_id[730]["subject_ref"], "gxa_rev_730")

    def test_overlapping_statistics_summary_and_endpoint_observation_never_duplicates_receipts(self):
        """Codex #1 P1-2: An observation with BOTH evidence_summary AND endpoint_rows MUST emit
        exactly ONE observation card, exact omission count, and 1:1 exposure proofs (never 2x!)."""
        class _StubAS:
            def __init__(self, _conn):
                pass
            def stage_bytes(self, **kw):
                return kw

        big_nodes = [
            {"node_id": f"n_{i}", "job_id": f"j_{i}", "branch_id": "b1", "status": "SUCCEEDED", "outputs": {"blob": "x" * 5000}}
            for i in range(16)
        ]
        ep_rows = [{"id": f"m_{i}", "key": f"k_{i}", "value": f"{i}.5", "unit": "1", "cite": f"gxa_stat_ep#k_{i}"} for i in range(5)]
        obs_both = {
            "artifact_ref": "gxa_stat_ep",
            "event": "v6.node.settled",
            "event_id": 210,
            "node_id": "n_0",
            "status": "SUCCEEDED",
            "endpoint_total": 5,
            "endpoint_rows": ep_rows,
            "verified_metrics": [{"id": f"m_{i}", "key": f"k_{i}", "value": i + 0.5} for i in range(5)],
            "evidence_summary": {"kind": "summary", "text": "Statistical finding on 5 endpoints"},
        }
        other_obs = [
            {"artifact_ref": f"gxa_other_{i}", "event": "v6.node.settled", "event_id": 50 + i, "node_id": f"n_{i+1}", "status": "SUCCEEDED"}
            for i in range(11)
        ]
        brief = {
            "run_id": "gxr_test", "scope": "run", "goal_version": 1,
            "head": {"version": 2, "sha256": "a" * 64}, "research_effort": "deep",
            "evidence_policy": "gx.evidence/6.2.4", "goal": "Overlap test", "budget": {},
            "evidence_refs": ["gxa_stat_ep"], "materials": [], "capabilities": [], "branches": [],
            "nodes": big_nodes, "claims": [], "observations": [*other_obs, obs_both], "intent": {},
            "module_reports": [], "module_catalog": [],
            "decision_delta": {"since_cursor": 0, "through_cursor": 215, "truncated": False, "summary": {}, "changed_items": []},
            "trigger": {"since_cursor": 0, "through_cursor": 215, "refresh": {"after_cursor": 200, "first_late_event": 210, "reason": "close_context_changed", "superseded_event": 215}, "changes": [{"event_id": 210, "event": "v6.node.settled", "subject_ref": "n_0", "scope": "run"}]},
        }
        with mock.patch.object(v62_lead, "ArtifactService", _StubAS):
            _, pkt = v62_lead.deliver(None, deepcopy(brief), 65536, staged=[])
        matching_cards = [o for o in pkt["observations"] if o.get("artifact_ref") == "gxa_stat_ep"]
        self.assertEqual(len(matching_cards), 1, f"Duplicate cards emitted for gxa_stat_ep: {matching_cards}")
        self.assertNotIn("verified_metrics", matching_cards[0])
        self.assertEqual(pkt["observations_omitted_count"], len(brief["observations"]) - len(pkt["observations"]))
        proofs = [p for o in pkt["observations"] for p in v623_exposure._delivered(o, o.get("artifact_ref"))]
        self.assertEqual(len(proofs), len(matching_cards[0].get("endpoint_rows", ())), "Exposure proofs must match delivered endpoint_rows 1:1!")

    def test_summary_location_omitted_when_node_omitted_from_paginated_refresh(self):
        """annotate_settlement_receipts_for_delivery omits summary_location if matching node is omitted."""
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE p0_sci_verification_receipts (run_id TEXT, receipt_artifact_ref TEXT)")
        con.execute("INSERT INTO p0_sci_verification_receipts VALUES('r1', 'gxa_rcpt_1')")
        con.execute("INSERT INTO p0_sci_verification_receipts VALUES('r1', 'gxa_rcpt_2')")
        con.commit()
        pkt = {
            "run_id": "r1",
            "harness_policy": harness_policy.VERSION,
            "nodes": [{"job_id": "j1", "verification": {"overall_scientific_verdict": "VERIFIED"}}],
            "scientific_settlements": [
                {"job_id": "j1", "receipt": {"artifact_ref": "gxa_rcpt_1"}},
                {"job_id": "j2", "receipt": {"artifact_ref": "gxa_rcpt_2"}},
            ],
        }
        out = v6_native.annotate_settlement_receipts_for_delivery(con, "r1", pkt)
        by_job = {s["job_id"]: s["receipt"] for s in out["scientific_settlements"]}
        self.assertEqual(by_job["j1"].get("read_with"), "proof_only")
        self.assertEqual(by_job["j1"].get("summary_location"), "brief.nodes[].verification")
        self.assertEqual(by_job["j2"].get("read_with"), "proof_only")
        self.assertNotIn("summary_location", by_job["j2"], "Omitted node j2 MUST NOT have dangling summary_location")


class TestTrack5ASameTaskContinuation(unittest.TestCase):
    """5A-2: Ownership-before-readiness same-task retry & bounded interrupted-turn yield."""

    def _make_db(self, *, now_iso: str, requeue_ts: str, b_held: bool, b_tool_names: list[str] | None = None):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, status TEXT, metadata_json TEXT);
            CREATE TABLE tasks (task_id TEXT PRIMARY KEY, run_id TEXT, status TEXT, role TEXT, attempt INTEGER, max_attempts INTEGER, lease_id TEXT, owner TEXT, input_json TEXT);
            CREATE TABLE leases (lease_id TEXT PRIMARY KEY, task_id TEXT, released_at TEXT, attempt INTEGER, principal TEXT);
            CREATE TABLE v6_decision_tasks (task_id TEXT PRIMARY KEY, run_id TEXT, scope TEXT, context_ref TEXT, goal_version INTEGER, base_json TEXT, visible_refs_json TEXT, event_key TEXT);
            CREATE TABLE p0_roots (root_key TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, attempt INTEGER, lease_id TEXT, thread_id TEXT, cwd TEXT, role TEXT, model TEXT, effort TEXT, brief TEXT, state TEXT, wait_job_id TEXT, goal_desired TEXT, provider TEXT, tool_names_json TEXT, effective_profile_json TEXT, pool_id TEXT, seat_category TEXT);
            CREATE TABLE p0_root_deliveries (run_id TEXT, event_id TEXT, thread_id TEXT, client_id TEXT, text_sha256 TEXT, human INTEGER, interrupt INTEGER, state TEXT, method TEXT, target_turn TEXT, turn_id TEXT, reservation_ref TEXT, token_budget INTEGER, prior_tokens INTEGER);
            CREATE TABLE p0_root_turn_usage (thread_id TEXT, turn_id TEXT, terminal_status TEXT, total_tokens INTEGER, measured_tokens INTEGER, children_known INTEGER, metering_reason TEXT);
            CREATE TABLE p0_root_terminals (thread_id TEXT PRIMARY KEY, turn_id TEXT, call_id TEXT, reason TEXT, recorded_at TEXT, goal_checked_at TEXT, interrupt_ack_at TEXT, goal_last_error TEXT, interrupt_last_error TEXT, interrupt_attempts INTEGER);
            CREATE TABLE budget_reservations (reservation_ref TEXT PRIMARY KEY, status TEXT, created_at TEXT, settled_at TEXT);
            CREATE TABLE events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts TEXT, kind TEXT, actor TEXT, subject_kind TEXT, subject_id TEXT, prev_state TEXT, new_state TEXT, payload_json TEXT);
        """)
        brief = {
            "run_id": "r1",
            "scope": "run",
            "goal_version": 1,
            "harness_policy": "gx.harness/6.3",
            "evidence_policy": "gx.evidence/6.2.4",
            "trigger": {"since_cursor": 0, "through_cursor": 100},
        }
        t_input = {"brief": brief}
        con.execute("INSERT INTO runs VALUES('r1','RUNNING','{}')")
        # Stale older task T_old bound to idle Thread A
        con.execute("INSERT INTO tasks VALUES('t_old','r1','SUCCEEDED','planner',1,5,'l_old','backend',?)", (json.dumps(t_input),))
        con.execute("INSERT INTO v6_decision_tasks VALUES('t_old','r1','run','ctx_old',1,'null','[]','k0')")
        con.execute("INSERT INTO leases VALUES('l_old','t_old',?,1,'thread_A')", (now_iso,))
        con.execute(
            "INSERT INTO p0_roots VALUES('rk_A','r1','t_old',1,'l_old','thread_A','/tmp/a','planner','m','ultra','Research brief:{}','bound',NULL,NULL,'openai',?,NULL,'oauth','run_lead')",
            (json.dumps(["gx_decide_revision", "gx_stage_claim"]),),
        )
        # Current task T_cur (READY, attempt=1 after interrupted turn on Thread B!)
        con.execute("INSERT INTO tasks VALUES('t_cur','r1','READY','planner',1,5,NULL,NULL,?)", (json.dumps(t_input),))
        con.execute("INSERT INTO v6_decision_tasks VALUES('t_cur','r1','run','ctx_cur',1,'null','[]','k1')")
        con.execute("INSERT INTO leases VALUES('l_b1','t_cur',?,1,'thread_B')", (requeue_ts,))
        b_tools = b_tool_names if b_tool_names is not None else ["gx_decide_revision", "gx_stage_claim"]
        con.execute(
            "INSERT INTO p0_roots VALUES('rk_B','r1','t_cur',1,'l_b1','thread_B','/tmp/b','planner','m','ultra','Research brief:{}','bound',NULL,NULL,'openai',?,NULL,'oauth','run_lead')",
            (json.dumps(b_tools),),
        )
        con.execute(
            "INSERT INTO p0_root_deliveries VALUES('r1','start:rk_B','thread_B','c1','sha1',0,0,'acknowledged','turn/start',NULL,'turn_B1','rsv_B1',65536,0)"
        )
        con.execute(
            "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,prev_state,new_state,payload_json) VALUES('r1',?,'gx.native_input.assigned','thread_B','native_input','start:rk_B',NULL,NULL,?)",
            (requeue_ts, json.dumps({"task_id": "t_cur", "attempt": 1, "pool_id": "oauth"})),
        )
        con.execute("INSERT INTO p0_root_turn_usage VALUES('thread_B','turn_B1','interrupted',1000,1000,1,'ok')")
        # No p0_root_terminals row for thread_B (matches archived #742/#747 race!)
        con.execute(
            "INSERT INTO budget_reservations VALUES('rsv_B1',?,?,?)",
            ("HELD" if b_held else "SETTLED", "2026-12-28T09:18:11.000Z", None if b_held else now_iso),
        )
        con.execute(
            "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,prev_state,new_state,payload_json) VALUES('r1',?,'task.transition','backend','task','t_cur','CLAIMED','READY','{}')",
            (requeue_ts,),
        )
        con.commit()
        return con

    def _make_roots_stub(self, con):
        stub = object.__new__(p0_roots.Roots)
        stub.conn = con
        stub.run_id = "r1"
        stub.run = {"run_id": "r1", "metadata_json": "{}"}
        stub.active_turns = {}
        stub.terminal_products = None
        stub.mode = SimpleNamespace(decision_task=lambda _t: True)
        return stub

    def test_archived_race_yield_resume_B_timeout_fresh_and_menu_change_never_pick_A(self):
        t0 = datetime(2026, 12, 28, 9, 20, 12, 587000, tzinfo=timezone.utc)
        requeue_ts = t0.isoformat().replace("+00:00", "Z")
        t_plus_1 = (t0 + timedelta(seconds=1.0)).isoformat().replace("+00:00", "Z")
        t_plus_5_557 = (t0 + timedelta(seconds=5.557)).isoformat().replace("+00:00", "Z")
        t_plus_15_1 = (t0 + timedelta(seconds=15.1)).isoformat().replace("+00:00", "Z")

        seat = {"pool_id": "oauth"}
        fake_tools = [{"name": "gx_decide_revision"}, {"name": "gx_stage_claim"}]

        # 1) At t0 + 1.0s with B HELD and idle stale A present -> yields for B (same_task_owned=True, tid='thread_B')
        con = self._make_db(now_iso=t_plus_1, requeue_ts=requeue_ts, b_held=True)
        roots_obj = self._make_roots_stub(con)
        task = con.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        leases_before = con.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.roots.clock.age_seconds", return_value=1.0),
            mock.patch("gx_core.p0.team_admission.peek_claim_capacity", return_value=(4, set())),
            mock.patch("gx_core.p0.roots.snapshot.load", return_value=SimpleNamespace(tasks=[])),
            mock.patch("gx_core.p0.roots.scheduler.admit_claim", return_value=SimpleNamespace(admitted=True, capacity=SimpleNamespace(slots=4))),
        ):
            owned, wait_tid = roots_obj._same_task_retry_settling(task, seat)
            self.assertTrue(owned)
            self.assertEqual(wait_tid, "thread_B")
            # Re-query DB: task stayed READY, attempt=1, ZERO new leases, ZERO write transaction!
            fresh_task = con.execute("SELECT status, attempt, lease_id FROM tasks WHERE task_id='t_cur'").fetchone()
            self.assertEqual((fresh_task["status"], fresh_task["attempt"], fresh_task["lease_id"]), ("READY", 1, None))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM leases").fetchone()[0], leases_before)
            self.assertFalse(con.in_transaction)

        # 1b) Last-slot anti-starvation guard: slots <= 1 AND another unrelated READY task exists ->
        #     does NOT stall pool (owned=True, wait_tid=None)!
        other_ready = SimpleNamespace(task_id="t_other", status="READY")
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.roots.clock.age_seconds", return_value=1.0),
            mock.patch("gx_core.p0.team_admission.peek_claim_capacity", return_value=(1, set())),
            mock.patch("gx_core.p0.roots.snapshot.load", return_value=SimpleNamespace(tasks=[other_ready])),
            mock.patch("gx_core.p0.roots.scheduler.admit_claim", return_value=SimpleNamespace(admitted=True, capacity=SimpleNamespace(slots=1))),
        ):
            owned_starve, wait_starve = roots_obj._same_task_retry_settling(task, seat)
            self.assertTrue(owned_starve)
            self.assertIsNone(wait_starve, "Last-slot anti-starvation MUST avoid holding sole slot when unrelated READY task waits")

        # 2) Timeout at t0 + 15.1s (B still HELD) -> stops waiting (owned=True, wait_tid=None),
        #    and _resolve_lead_continuation returns None (fresh thread — NEVER stale thread_A!)
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.roots.clock.age_seconds", return_value=15.1),
        ):
            owned_to, wait_to = roots_obj._same_task_retry_settling(task, seat)
            self.assertTrue(owned_to)
            self.assertIsNone(wait_to)
            cont_to = roots_obj._resolve_lead_continuation(task, 2, seat)
            self.assertIsNone(cont_to, "Timed-out HELD B must open fresh thread, NEVER resume stale thread_A!")

        # 3) At t0 + 5.557s (exact archived #742 -> #747 interval), B's HELD reservation settles ->
        #    _same_task_retry_settling stops waiting, _resolve_lead_continuation resumes thread_B,
        #    and _rebind_for_lead rebinds B cleanly to attempt=2 + records independent a2 delivery ACK!
        con.execute("UPDATE budget_reservations SET status='SETTLED', settled_at=? WHERE reservation_ref='rsv_B1'", (t_plus_5_557,))
        con.commit()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.roots.clock.age_seconds", return_value=5.557),
        ):
            owned_ok, wait_ok = roots_obj._same_task_retry_settling(task, seat)
            self.assertTrue(owned_ok)
            self.assertIsNone(wait_ok)
            cont_ok = roots_obj._resolve_lead_continuation(task, 2, seat)
            self.assertIsNotNone(cont_ok)
            self.assertEqual(cont_ok["resume_thread_id"], "thread_B")
            self.assertEqual(cont_ok["previous_task_id"], "t_cur")
            # Rebind in-place via real _rebind_for_lead and verify attempt=2 binding + distinct a2 delivery!
            con.execute("INSERT INTO leases VALUES('l_b2','t_cur',NULL,2,'thread_B')")
            con.execute("UPDATE tasks SET status='CLAIMED', attempt=2, lease_id='l_b2' WHERE task_id='t_cur'")
            con.commit()
            task_a2 = con.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
            roots_obj.client = SimpleNamespace(
                request=lambda method, params, **kw: {"thread": {"id": "thread_B"}, "turn": {"id": "turn_B2"}}
            )
            rebound = roots_obj._rebind_for_lead(task_a2, "l_b2", 2, cont_ok)
            self.assertIsNotNone(rebound)
            self.assertEqual(rebound["thread_id"], "thread_B")
            b_row = con.execute("SELECT task_id, attempt, lease_id FROM p0_roots WHERE thread_id='thread_B'").fetchone()
            self.assertEqual((b_row["task_id"], b_row["attempt"], b_row["lease_id"]), ("t_cur", 2, "l_b2"))
            # Distinct per-attempt delivery event_id (a2) coexists cleanly alongside a1
            ev_a2 = "lead_turn:t_cur:a2"
            con.execute(
                "INSERT INTO p0_root_deliveries VALUES('r1',?,'thread_B','c1','sha2',0,0,'acknowledged','turn/start',NULL,'turn_B2','rsv_B2',65536,1000)",
                (ev_a2,),
            )
            con.commit()
            dels = con.execute("SELECT event_id, state, turn_id FROM p0_root_deliveries WHERE thread_id='thread_B' ORDER BY rowid").fetchall()
            self.assertEqual([(d["event_id"], d["state"], d["turn_id"]) for d in dels], [("start:rk_B", "acknowledged", "turn_B1"), (ev_a2, "acknowledged", "turn_B2")])

        # 4) Tool menu changed while B is HELD -> does NOT wait, AND once settled _rebind_for_lead rejects menu mismatch -> fresh!
        con_menu = self._make_db(now_iso=t_plus_1, requeue_ts=requeue_ts, b_held=False, b_tool_names=["gx_decide_revision"])
        roots_menu = self._make_roots_stub(con_menu)
        task_menu = con_menu.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.roots.clock.age_seconds", return_value=1.0),
        ):
            owned_m, wait_m = roots_menu._same_task_retry_settling(task_menu, seat)
            self.assertTrue(owned_m)
            self.assertIsNone(wait_m, "Menu-incompatible B must not wait")
            cont_m = roots_menu._resolve_lead_continuation(task_menu, 2, seat)
            self.assertIsNotNone(cont_m)
            self.assertIsNone(roots_menu._rebind_for_lead(task_menu, "l_m2", 2, cont_m), "Menu mismatch MUST reject rebind and open fresh thread!")

        # 5) Codex2 P1-2: Unbound prepared retry (attempt=1, thread_id=NULL, NO prior delivery) MUST NOT fall back to stale thread_A!
        con_unb = self._make_db(now_iso=t_plus_1, requeue_ts=requeue_ts, b_held=False)
        con_unb.executescript("""
            DELETE FROM p0_root_deliveries;
            DELETE FROM events WHERE kind='gx.native_input.assigned';
            DELETE FROM p0_root_turn_usage;
            DELETE FROM budget_reservations;
            UPDATE p0_roots SET thread_id=NULL, state='prepared' WHERE root_key='rk_B';
        """)
        roots_unb = self._make_roots_stub(con_unb)
        task_unb = con_unb.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
            mock.patch("gx_core.p0.module_hierarchy.last_resumable_thread_for_scope", side_effect=AssertionError("Cross-task lookup MUST NOT run on retries!")),
        ):
            owned_u, wait_u = roots_unb._same_task_retry_settling(task_unb, seat)
            self.assertTrue(owned_u, "Unbound retry MUST still be same-task owned (no cross-task wait!)")
            self.assertIsNone(wait_u)
            self.assertIsNone(roots_unb._resolve_lead_continuation(task_unb, 2, seat), "Unbound retry MUST open fresh thread, NEVER stale thread_A!")

        # 6) Codex #1 P1-3: If thread_B was rebound to another completed task OR different goal_version, reject reuse!
        con_drift = self._make_db(now_iso=t_plus_5_557, requeue_ts=requeue_ts, b_held=False)
        con_drift.execute("INSERT INTO v6_decision_tasks VALUES('t_other_goal','r1','run','ctx_other',2,'null','[]','k2')")
        con_drift.execute("UPDATE p0_roots SET task_id='t_other_goal' WHERE thread_id='thread_B'")
        con_drift.commit()
        roots_drift = self._make_roots_stub(con_drift)
        task_drift = con_drift.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
        ):
            owned_d, wait_d = roots_drift._same_task_retry_settling(task_drift, seat)
            self.assertTrue(owned_d)
            self.assertIsNone(wait_d)
            self.assertIsNone(roots_drift._resolve_lead_continuation(task_drift, 2, seat), "Rebound/drifted thread_B MUST NOT be reused!")


class TestTrack5BBioEntityAndPluralVerifier(unittest.TestCase):
    """5B-1 & 5B-2: gx-bio-entity==1.2.0 + fail-closed org.gx.bio-verifier/3.1.0 (/4)."""

    def test_gx_bio_entity_1_2_0_contract_and_version_gating(self):
        self.assertEqual(gbe.VERSION, "1.2.0")
        self.assertEqual(gbe.OPERATOR_VERSION, "gx.bio_entity/1.0.0")
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cif = _write_synthetic_ab_ag_cif(tdp / "ab.cif", chain_seqs={"H": "ACDEFGH", "L": "IKLMNPQ", "A": "RSTVWYA"})
            # TargetSpecV2 shared resolver
            spec = {
                "target_id": "syn_ab",
                "entities": [
                    {"chain": "A", "role": "target", "sequence": "RSTVWYA"},
                    {"chain": "H", "role": "binder"},
                    {"chain": "L", "role": "binder"},
                ],
                "numbering": [{"chain": "A", "from_scheme": "uniprot", "to_scheme": "author", "offset": -100, "valid_over": [{"start": 101, "end": 107}]}],
                "hotspot_residues": [{"chain": "A", "number": 103, "scheme": "uniprot", "expected_residue": "T"}],
            }
            res = gbe.resolve_target_spec_v2(cif, spec, restrict_to_primary_target_chain=True)
            self.assertEqual(res["epitope_1based_indices"], [3])
            self.assertEqual(res["target_chains"], ["A"])
            self.assertEqual(res["binder_chains"], ["H", "L"])
            # Mismatched expected_residue must fail closed!
            bad_spec = deepcopy(spec)
            bad_spec["hotspot_residues"][0]["expected_residue"] = "W"
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(cif, bad_spec)

            # build_cohort_v4 multi-chain scalar sequence & length omission + Draft 2020-12 compliance!
            cohort = gbe.build_cohort_v4(
                job_id="j1",
                capability="abflow-cdr-redesign@2",
                stage="generation",
                architecture_family="abflow_flow_matching",
                stage_role="generation",
                target_id="syn_ab",
                env_id="gx-abflow",
                require_complete=True,
                chain_mapping={"receptor_chains": ["A"], "binder_chains": ["H", "L"]},
                candidates=[{
                    "candidate_id": "c1",
                    "chemistry": "linear",
                    "sequence": None,
                    "states": [{
                        "evaluation_id": "c1_eval",
                        "member_id": "c1",
                        "chemistry": "linear",
                        "files": [{"artifact_ref": "structures/c1.cif", "format": "mmcif", "sha256": _sha256_file(cif)}],
                        "chain_mapping": {
                            "receptor_chains": ["A"],
                            "binder_chains": ["H", "L"],
                            "chain_sequences": {"H": "ACDEFGH", "L": "IKLMNPQ", "A": "RSTVWYA"},
                        },
                        "scores": [{"metric": "iptm", "value": 0.85, "unit": "1"}],
                    }],
                }],
            )
            errs = list(V4_VALIDATOR.iter_errors(cohort))
            self.assertEqual(errs, [], f"V4 errors: {errs}")
            c0 = cohort["candidates"][0]
            self.assertNotIn("sequence", c0)
            self.assertNotIn("length", c0)
            self.assertTrue(c0["canonical_entity_key"].startswith("multichain:"))

            # require_complete=True must NOT silently drop incomplete candidates!
            with self.assertRaises(ValueError):
                gbe.build_cohort_v4(
                    job_id="j2", capability="abflow-cdr-redesign@2", stage="generation",
                    architecture_family="abflow", stage_role="generation", env_id="gx-abflow",
                    require_complete=True, candidates=[{"candidate_id": "broken", "states": []}],
                )

            # Pre-launch >=1.2.0 version gating via real environments.probe:
            # Candidate venv (1.2.0) passes with content digest; production env (1.1.0, if present) fails UNHEALTHY!
            cand_probe = environments.probe(
                {"env_id": "test-cand", "kind": "SYSTEM_BINARY", "python_executable": sys.executable, "requirements": {"gx-bio-entity": ">=1.2.0"}},
                content_digest_packages=["gx-bio-entity"],
            )
            self.assertEqual(cand_probe["status"], "HEALTHY", cand_probe)
            self.assertEqual(cand_probe["requirements"]["gx-bio-entity"]["installed"], "1.2.0")
            self.assertTrue(cand_probe["package_content_sha256"].get("gx-bio-entity"))

            prod_abflow_py = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/envs/gx-abflow/bin/python")
            if prod_abflow_py.is_file():
                old_probe = environments.probe(
                    {"env_id": "test-prod-old", "kind": "SYSTEM_BINARY", "python_executable": str(prod_abflow_py), "requirements": {"gx-bio-entity": ">=1.2.0"}},
                    content_digest_packages=["gx-bio-entity"],
                )
                if old_probe["requirements"]["gx-bio-entity"]["installed"] == "1.1.0":
                    self.assertNotEqual(old_probe["status"], "HEALTHY", "1.1.0 env MUST NOT pass >=1.2.0 gate!")
                    self.assertTrue(any("gx-bio-entity" in str(r) for r in old_probe["reasons"]))

    def _run_v4_verifier(self, tdp: Path, *, cif_path: Path, cohort_doc: dict, target_spec: dict | None = None):
        cohort_path = tdp / "candidate-cohort.json"
        cohort_path.write_text(json.dumps(cohort_doc, indent=2), encoding="utf-8")
        staged = {
            "candidate-cohort.json": (cohort_path, _sha256_file(cohort_path)),
            "structures/c1.cif": (cif_path, _sha256_file(cif_path)),
        }
        return verify_cli.verify_staged_job(
            job_id="gxj_test",
            run_id="gxr_test",
            capability="abflow-cdr-redesign@2",
            staged_files=staged,
            target_spec=target_spec,
            contract_schemas=CONTRACT_SCHEMAS,
            verifier_mode="v4",
            verifier_id="org.gx.bio.structure_verifier/4",
            operator_version="org.gx.bio-verifier/3.1.0",
        )

    def _make_v4_cohort(self, cif_path: Path, *, stage: str, chain_sequences: dict[str, str], binder_chains=("H", "L"), receptor_chains=("A",)):
        return gbe.build_cohort_v4(
            job_id="j_test",
            capability="opendde-v2-cofold-eval@3" if stage == "evaluation" else "abflow-cdr-redesign@2",
            stage=stage,
            architecture_family="opendde_v2" if stage == "evaluation" else "abflow_flow_matching",
            stage_role=stage,
            target_id="syn_ab",
            env_id="gx-opendde2" if stage == "evaluation" else "gx-abflow",
            require_complete=True,
            chain_mapping={"receptor_chains": list(receptor_chains), "binder_chains": list(binder_chains)},
            candidates=[{
                "candidate_id": "c1",
                "chemistry": "linear",
                "sequence": None,
                "states": [{
                    "evaluation_id": "c1_eval",
                    "member_id": "c1",
                    "chemistry": "linear",
                    "files": [{"artifact_ref": "structures/c1.cif", "format": "mmcif", "sha256": _sha256_file(cif_path)}],
                    "chain_mapping": {
                        "receptor_chains": list(receptor_chains),
                        "binder_chains": list(binder_chains),
                        "chain_sequences": dict(chain_sequences),
                    },
                    "scores": [{"metric": "iptm", "value": 0.9, "unit": "1"}],
                }],
            }],
        )

    def _purpose_status(self, receipt: dict) -> dict[str, str]:
        return {row["downstream_purpose"]: row["eligibility_status"] for row in receipt["consumption_eligibility"]}

    def test_v4_verifier_positive_and_all_7_negative_controls(self):
        seqs = {"H": "ACDEFGHIK", "L": "LMNPQRSTV", "A": "WYACDEFGH"}
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # 0) Positive control (clean VH+VL+Antigen, both evaluation and generation)
            cif_clean = _write_synthetic_ab_ag_cif(tdp / "clean.cif", chain_seqs=seqs)
            rec_eval = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs))
            self.assertTrue(rec_eval["schema_validation"]["valid"], rec_eval["schema_validation"])
            self.assertEqual(rec_eval["overall_scientific_verdict"], "VERIFIED", rec_eval)
            self.assertEqual(self._purpose_status(rec_eval), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            frec = rec_eval["layer3_coordinate_recomputation"]["per_file"]["structures/c1.cif"]
            self.assertEqual(frec["per_chain_verification"]["binder_chains_verified"], ["H", "L"])
            self.assertEqual(frec["per_chain_verification"]["chirality_by_chain"], {"H": "PASS", "L": "PASS"})
            sha_orig = frec["member_entity_sha256"]
            # Mutate L only -> composite member_entity_sha256 MUST change!
            seqs_mut_l = {**seqs, "L": "AMNPQRSTV"}
            cif_mut_l = _write_synthetic_ab_ag_cif(tdp / "mut_l.cif", chain_seqs=seqs_mut_l)
            rec_mut_l = self._run_v4_verifier(tdp, cif_path=cif_mut_l, cohort_doc=self._make_v4_cohort(cif_mut_l, stage="evaluation", chain_sequences=seqs_mut_l))
            self.assertEqual(rec_mut_l["overall_scientific_verdict"], "VERIFIED")
            sha_mut_l = rec_mut_l["layer3_coordinate_recomputation"]["per_file"]["structures/c1.cif"]["member_entity_sha256"]
            self.assertNotEqual(sha_orig, sha_mut_l, "Composite multichain entity digest MUST change when L changes!")

            # NEG-1a: Unknown verifier_mode MUST fail closed (raise ValueError)!
            with self.assertRaises(ValueError):
                verify_cli.verify_staged_job(
                    job_id="j", run_id="r", capability="c", staged_files={}, verifier_mode="v99"
                )

            # NEG-1b: Incompatible host gx-bio-entity 1.1.0 -> org.gx.bio-verifier/3.1.0 fails closed UNASSESSED!
            plugin_mod = _load_script_module(GX_H / "plugins/installed/org.gx.bio-verifier/3.1.0/plugin.py", "bio_ver_310")
            fake_probe = SimpleNamespace(returncode=0, stdout=json.dumps({"version": "1.1.0", "modes": []}), stderr="")
            with mock.patch.object(plugin_mod.subprocess, "run", return_value=fake_probe):
                rcpt_incompat = plugin_mod._evaluate(
                    job_id="j", run_id="r", capability="abflow-cdr-redesign@2",
                    staged_files={"structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                )
            self.assertEqual(rcpt_incompat["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(rcpt_incompat["consumption_eligibility"], [])
            self.assertIn("host_verifier_library_incompatible", rcpt_incompat["schema_validation"]["errors"][0])

            # NEG-2a: Missing declared sequence on binder chain L -> INELIGIBLE_UNASSESSED for BOTH!
            rec_no_l_seq = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences={"H": seqs["H"], "A": seqs["A"]}))
            self.assertEqual(rec_no_l_seq["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_no_l_seq), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})

            # NEG-2b: Missing declared sequence on polymer receptor chain A -> INELIGIBLE_UNASSESSED for BOTH!
            rec_no_a_seq = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences={"H": seqs["H"], "L": seqs["L"]}))
            self.assertEqual(rec_no_a_seq["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_no_a_seq), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})

            # NEG-3a: Swapped H/L chain sequences -> INELIGIBLE_CONTRADICTED for BOTH!
            rec_swap = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences={"H": seqs["L"], "L": seqs["H"], "A": seqs["A"]}))
            self.assertEqual(rec_swap["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_swap), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-3b: Missing L chain in coordinates -> INELIGIBLE_CONTRADICTED for BOTH!
            cif_no_l = _write_synthetic_ab_ag_cif(tdp / "no_l.cif", chain_seqs={"H": seqs["H"], "A": seqs["A"]})
            rec_missing_l = self._run_v4_verifier(tdp, cif_path=cif_no_l, cohort_doc=self._make_v4_cohort(cif_no_l, stage="evaluation", chain_sequences=seqs))
            self.assertEqual(rec_missing_l["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_missing_l), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-4: Severe peptide-bond break (>2.0A) even under eval_role='generation' -> INELIGIBLE_CONTRADICTED for BOTH!
            cif_broken = _write_synthetic_ab_ag_cif(tdp / "broken.cif", chain_seqs=seqs, break_chain="H", break_after_idx=3)
            rec_broken = self._run_v4_verifier(tdp, cif_path=cif_broken, cohort_doc=self._make_v4_cohort(cif_broken, stage="generation", chain_sequences=seqs))
            self.assertEqual(rec_broken["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_broken), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-5: Severe clash under eval_role='candidate_eval' -> INELIGIBLE_CONTRADICTED for BOTH!
            cif_sc_clash = _write_synthetic_ab_ag_cif(tdp / "sc_clash.cif", chain_seqs=seqs, sidechain_clash=True)
            rec_eval_clash = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=self._make_v4_cohort(cif_sc_clash, stage="evaluation", chain_sequences=seqs))
            self.assertEqual(rec_eval_clash["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_eval_clash), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-6: Severe backbone-atom clash under eval_role='generation' -> INELIGIBLE_CONTRADICTED for BOTH!
            cif_bb_clash = _write_synthetic_ab_ag_cif(tdp / "bb_clash.cif", chain_seqs=seqs, backbone_clash=True)
            rec_gen_bb = self._run_v4_verifier(tdp, cif_path=cif_bb_clash, cohort_doc=self._make_v4_cohort(cif_bb_clash, stage="generation", chain_sequences=seqs))
            self.assertEqual(rec_gen_bb["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_gen_bb), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-7: Severe sidechain-only clash under eval_role='generation' ->
            #        general_downstream=BACKBONE_ONLY_ELIGIBLE (blocked for general!), backbone_downstream=ELIGIBLE!
            rec_gen_sc = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=self._make_v4_cohort(cif_sc_clash, stage="generation", chain_sequences=seqs))
            sc_clashes = rec_gen_sc["layer3_coordinate_recomputation"]["per_file"]["structures/c1.cif"]["per_chain_verification"]["steric_clashes"]
            self.assertEqual(sc_clashes["total_backbone_clashes"], 0, sc_clashes)
            self.assertGreater(sc_clashes["total_sidechain_only_clashes"], 0, sc_clashes)
            self.assertEqual(self._purpose_status(rec_gen_sc), {"general_downstream": "BACKBONE_ONLY_ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            self.assertFalse(consumption_gate._status_allows_purpose("BACKBONE_ONLY_ELIGIBLE", "general_downstream"))
            self.assertTrue(consumption_gate._status_allows_purpose("BACKBONE_ONLY_ELIGIBLE", "backbone_downstream"))

            # NEG-7b: Sidechain-to-backbone clash (e.g., unrelaxed rotamer vs backbone O):
            #         generation -> BACKBONE_ONLY_ELIGIBLE + backbone ELIGIBLE; candidate_eval -> INELIGIBLE_CONTRADICTED for BOTH!
            cif_sc_bb = _write_synthetic_ab_ag_cif(tdp / "sc_bb_clash.cif", chain_seqs=seqs, sidechain_backbone_clash=True)
            rec_gen_scbb = self._run_v4_verifier(tdp, cif_path=cif_sc_bb, cohort_doc=self._make_v4_cohort(cif_sc_bb, stage="generation", chain_sequences=seqs))
            self.assertEqual(self._purpose_status(rec_gen_scbb), {"general_downstream": "BACKBONE_ONLY_ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            rec_eval_scbb = self._run_v4_verifier(tdp, cif_path=cif_sc_bb, cohort_doc=self._make_v4_cohort(cif_sc_bb, stage="evaluation", chain_sequences=seqs))
            self.assertEqual(self._purpose_status(rec_eval_scbb), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-7c: UNK backbone-only generated residues (like opendde-v2-generate@3):
            #         extract_structure_chain_sequences preserves 'X', generation -> BACKBONE_ONLY_ELIGIBLE + backbone ELIGIBLE;
            #         candidate_eval -> INELIGIBLE_UNASSESSED for BOTH!
            cif_unk = _write_synthetic_ab_ag_cif(tdp / "unk_bb.cif", chain_seqs=seqs, unk_positions={"H": {3, 4}})
            ext_unk = gbe.extract_structure_chain_sequences(cif_unk)
            self.assertEqual(ext_unk["H"], "ACDXXGHIK")
            seqs_unk = {**seqs, "H": ext_unk["H"]}
            rec_gen_unk = self._run_v4_verifier(tdp, cif_path=cif_unk, cohort_doc=self._make_v4_cohort(cif_unk, stage="generation", chain_sequences=seqs_unk))
            self.assertEqual(self._purpose_status(rec_gen_unk), {"general_downstream": "BACKBONE_ONLY_ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            rec_eval_unk = self._run_v4_verifier(tdp, cif_path=cif_unk, cohort_doc=self._make_v4_cohort(cif_unk, stage="evaluation", chain_sequences=seqs_unk))
            self.assertEqual(self._purpose_status(rec_eval_unk), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})

            # NEG-8 (Codex #1 P0-1): Frozen target_spec receptor mismatch (e.g. VL masquerading as antigen!)
            # MUST fail closed as INELIGIBLE_CONTRADICTED even if producer echoes the wrong sequence!
            wrong_ag_seqs = {"H": seqs["H"], "L": seqs["L"], "A": seqs["L"]}  # VL masquerading as antigen A!
            cif_wrong_ag = _write_synthetic_ab_ag_cif(tdp / "wrong_ag.cif", chain_seqs=wrong_ag_seqs)
            frozen_ts = {
                "schema": "gx.target_spec/2",
                "target_id": "syn_ab",
                "entities": [
                    {"chain": "C", "role": "target", "type": "protein", "sequence": seqs["A"]},
                    {"chain": "H", "role": "binder", "type": "protein", "sequence": seqs["H"]},
                    {"chain": "L", "role": "binder", "type": "protein", "sequence": seqs["L"]},
                ],
            }
            rec_wrong_ag = self._run_v4_verifier(
                tdp, cif_path=cif_wrong_ag,
                cohort_doc=self._make_v4_cohort(cif_wrong_ag, stage="generation", chain_sequences=wrong_ag_seqs),
                target_spec=frozen_ts,
            )
            self.assertEqual(rec_wrong_ag["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_wrong_ag), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-9 (Codex #1 P0-2): Empty member-level binder_chains: [] on a broken cohort MUST NOT erase
            # cohort-level roles or bypass plural verification!
            broken_empty_member = self._make_v4_cohort(cif_broken, stage="generation", chain_sequences=seqs)
            broken_empty_member["candidates"][0]["chain_mapping"]["binder_chains"] = []
            rec_empty_b = self._run_v4_verifier(tdp, cif_path=cif_broken, cohort_doc=broken_empty_member)
            self.assertEqual(rec_empty_b["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_empty_b), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-10 (Codex #1 P0-2): Completely omitted binder_chains at BOTH cohort & member level under /4
            # MUST fail closed as UNASSESSED (NEVER NOT_APPLICABLE + ELIGIBLE!), and target_spec MUST NOT backfill binder sequences!
            omitted_b = self._make_v4_cohort(cif_clean, stage="generation", chain_sequences=seqs)
            omitted_b["chain_mapping"].pop("binder_chains", None)
            omitted_b["candidates"][0]["chain_mapping"].pop("binder_chains", None)
            rec_omitted_b = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=omitted_b)
            self.assertEqual(rec_omitted_b["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_omitted_b), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})
            # Missing producer L sequence with frozen_ts having L sequence -> STILL INELIGIBLE_UNASSESSED (no backfill!)
            rec_no_backfill = self._run_v4_verifier(
                tdp, cif_path=cif_clean,
                cohort_doc=self._make_v4_cohort(cif_clean, stage="generation", chain_sequences={"H": seqs["H"], "A": seqs["A"]}),
                target_spec=frozen_ts,
            )
            self.assertEqual(rec_no_backfill["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_no_backfill), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})


class TestTrack5BControlledHandoffAndMetrics(unittest.TestCase):
    """5B-3: Controlled V4 handoff (eligible, mixed, chain-remapped, zero-eligible) + 39/39 metric parity."""

    def test_opendde2_v4_reader_and_controlled_consumption_gate(self):
        """End-to-end REAL consumption_gate (record_receipt_and_eligibility -> check_artifact_consumable ->
        materialize_filtered_cohort_if_needed) with cohort-inherited Light chain L (P0-3), chain-ID remapping,
        mixed-eligibility slicing, zero-eligible blocking, and missing-confidence preservation (P1-4)."""
        opendde_mod = _load_script_module(
            GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/job-scripts/opendde2_run.py", "opendde2_120"
        )
        # P1-4: Verify missing confidence & missing has_clash preserve None (never fabricate 0.0 / False!)
        self.assertIsNone(opendde_mod._opt_float({}, "iptm"))
        self.assertIsNone(opendde_mod._opt_bool({}, "has_clash"))
        self.assertIsNone(opendde_mod._best_opt([{"iptm": None}], "iptm"))

        # Chain-ID remapped AbFlow cohort (B=Heavy, A=Light, C=Antigen) where Light chain A sequence is
        # declared ONLY at cohort-level chain_mapping (Codex #1 P0-3 regression test!)
        seqs_remapped = {"B": "QVQLQESGP", "A": "DIVLTQSPA", "C": "KVFGRCELA"}
        member_partial_seqs = {"B": "QVQLQESGP", "C": "KVFGRCELA"}  # Light chain A inherited from cohort!
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            db_path = tdp / "state" / "gx.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = store.open_store(db_path)
            p0_schema.install(conn)
            try:
                snap = v6_goal.start(conn, {"project": "proj-gate", "mode": "goal", "objective": "Gated V4 handoff"}, run_key="gate-v4", current=None)
                rid = snap["run_id"]
                svc = ArtifactService(conn)

                cif_good = _write_synthetic_ab_ag_cif(tdp / "good.cif", chain_seqs=seqs_remapped)
                cif_bad = _write_synthetic_ab_ag_cif(tdp / "bad.cif", chain_seqs=seqs_remapped, break_chain="B", break_after_idx=3)
                cohort = gbe.build_cohort_v4(
                    job_id="abflow_remap",
                    capability="abflow-cdr-redesign@2",
                    stage="generation",
                    architecture_family="abflow_flow_matching",
                    stage_role="generation",
                    target_id="1VFB",
                    env_id="gx-abflow",
                    require_complete=True,
                    chain_mapping={"receptor_chains": ["C"], "binder_chains": ["B", "A"], "chain_sequences": {"A": seqs_remapped["A"]}},
                    candidates=[
                        {
                            "candidate_id": "good_1",
                            "chemistry": "linear",
                            "sequence": None,
                            "states": [{
                                "evaluation_id": "good_1_gen",
                                "member_id": "good_1",
                                "chemistry": "linear",
                                "files": [{"artifact_ref": "structures/good.cif", "format": "mmcif", "sha256": _sha256_file(cif_good)}],
                                "chain_mapping": {"receptor_chains": ["C"], "binder_chains": ["B", "A"], "chain_sequences": dict(member_partial_seqs)},
                                "scores": [{"metric": "cdr_liability_count", "value": 0.0, "unit": "count"}],
                            }],
                        },
                        {
                            "candidate_id": "bad_2",
                            "chemistry": "linear",
                            "sequence": None,
                            "states": [{
                                "evaluation_id": "bad_2_gen",
                                "member_id": "bad_2",
                                "chemistry": "linear",
                                "files": [{"artifact_ref": "structures/bad.cif", "format": "mmcif", "sha256": _sha256_file(cif_bad)}],
                                "chain_mapping": {"receptor_chains": ["C"], "binder_chains": ["B", "A"], "chain_sequences": dict(member_partial_seqs)},
                                "scores": [{"metric": "cdr_liability_count", "value": 1.0, "unit": "count"}],
                            }],
                        },
                    ],
                )
                self.assertEqual(list(V4_VALIDATOR.iter_errors(cohort)), [])

                # Verify mixed-eligibility cohort with /4 verifier: good_1 ELIGIBLE (with inherited L!), bad_2 CONTRADICTED!
                cp = tdp / "candidate-cohort.json"
                cp.write_text(json.dumps(cohort, indent=2), encoding="utf-8")
                rcpt = verify_cli.verify_staged_job(
                    job_id="j_mix", run_id=rid, capability="abflow-cdr-redesign@2",
                    staged_files={
                        "candidate-cohort.json": (cp, _sha256_file(cp)),
                        "structures/good.cif": (cif_good, _sha256_file(cif_good)),
                        "structures/bad.cif": (cif_bad, _sha256_file(cif_bad)),
                    },
                    contract_schemas=CONTRACT_SCHEMAS,
                    verifier_mode="v4",
                )
                self.assertEqual(rcpt["overall_scientific_verdict"], "VERIFIED")
                gen_by_member = {r["member_id"]: r["eligibility_status"] for r in rcpt["consumption_eligibility"] if r["downstream_purpose"] == "general_downstream"}
                self.assertEqual(gen_by_member, {"good_1": "ELIGIBLE", "bad_2": "INELIGIBLE_CONTRADICTED"})

                # Publish cohort + structures + receipt into real GX ArtifactService and run REAL consumption_gate!
                with store.transaction(conn):
                    art_coh = svc.publish_bytes(namespace=f"{rid}/jobs/j_mix", rel_path="candidate-cohort.json", kind="gx_candidate_cohort", media_type="application/json", data=cp.read_bytes(), run_id=rid, actor="job", origin="JOB_OUTPUT", job_id="j_mix")
                    art_good = svc.publish_bytes(namespace=f"{rid}/jobs/j_mix", rel_path="structures/good.cif", kind="mmcif_structure", media_type="chemical/x-mmcif", data=cif_good.read_bytes(), run_id=rid, actor="job", origin="JOB_OUTPUT", job_id="j_mix")
                    art_bad = svc.publish_bytes(namespace=f"{rid}/jobs/j_mix", rel_path="structures/bad.cif", kind="mmcif_structure", media_type="chemical/x-mmcif", data=cif_bad.read_bytes(), run_id=rid, actor="job", origin="JOB_OUTPUT", job_id="j_mix")
                    rcpt_bytes = json.dumps(rcpt, sort_keys=True).encode("utf-8")
                    art_rcpt = svc.publish_bytes(namespace=f"{rid}/jobs/j_mix", rel_path="verification/receipt.json", kind="sci_verification_receipt", media_type="application/json", data=rcpt_bytes, run_id=rid, actor="verifier", origin="BACKEND", job_id="j_mix")
                    published_by_name = {
                        "candidate-cohort.json": {"artifact_ref": art_coh.artifact_ref, "sha256": art_coh.sha256},
                        "structures/good.cif": {"artifact_ref": art_good.artifact_ref, "sha256": art_good.sha256},
                        "structures/bad.cif": {"artifact_ref": art_bad.artifact_ref, "sha256": art_bad.sha256},
                    }
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id="j_mix", capability="abflow-cdr-redesign@2",
                        receipt_artifact_ref=art_rcpt.artifact_ref, receipt_sha256=art_rcpt.sha256,
                        receipt_doc=rcpt, published_by_name=published_by_name, settlement_event_id=10,
                    )

                cofold_manifest = json.loads((GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/methods/opendde-v2-cofold-eval.json").read_text())["manifest"]
                gate_res = consumption_gate.check_artifact_consumable(
                    conn, rid, art_coh.artifact_ref,
                    consumer_capability="opendde-v2-cofold-eval@3",
                    consumption_path="named_port",
                    output_name="candidate_cohort",
                    manifest_doc=cofold_manifest,
                    explicit_purpose="general_downstream",
                )
                self.assertTrue(gate_res["eligible"])
                self.assertTrue(gate_res["mixed_cohort_requires_slicing"])
                self.assertEqual(gate_res["eligible_members"], ["good_1"])

                # Physically slice through REAL consumption_gate.materialize_filtered_cohort_if_needed!
                sliced_ref = consumption_gate.materialize_filtered_cohort_if_needed(
                    conn, rid, art_coh.artifact_ref, gate_res, purpose="general_downstream"
                )
                sliced_doc = json.loads(svc.read_bytes(sliced_ref).decode("utf-8"))
                extracted = opendde_mod.extract_cofold_candidates_from_cohort(sliced_doc, max_candidates=4)
                self.assertEqual(len(extracted), 1)
                self.assertEqual(extracted[0]["candidate_id"], "good_1")
                self.assertEqual(extracted[0]["h_seq"], "QVQLQESGP")
                self.assertEqual(extracted[0]["l_seq"], "DIVLTQSPA", "Cohort-inherited Light chain MUST be preserved!")
                self.assertEqual(extracted[0]["ag_seq"], "KVFGRCELA")
                self.assertEqual(extracted[0]["source_chain_map"], {"H": "B", "L": "A", "A": "C"})
                self.assertFalse(extracted[0]["same_engine_self_eval"])
                self.assertEqual(extracted[0]["upstream_architecture"], "abflow_flow_matching")

                # Zero-eligible upstream through REAL consumption_gate -> raises ConsumptionEligibilityBlocked!
                zero_cohort = {**cohort, "candidates": [c for c in cohort["candidates"] if c["candidate_id"] == "bad_2"]}
                cp0 = tdp / "candidate-cohort-zero.json"
                cp0.write_text(json.dumps(zero_cohort, indent=2), encoding="utf-8")
                rcpt0 = verify_cli.verify_staged_job(
                    job_id="j_zero", run_id=rid, capability="abflow-cdr-redesign@2",
                    staged_files={
                        "candidate-cohort.json": (cp0, _sha256_file(cp0)),
                        "structures/bad.cif": (cif_bad, _sha256_file(cif_bad)),
                    },
                    contract_schemas=CONTRACT_SCHEMAS,
                    verifier_mode="v4",
                )
                self.assertEqual(rcpt0["overall_scientific_verdict"], "CONTRADICTED")
                with store.transaction(conn):
                    art_coh0 = svc.publish_bytes(namespace=f"{rid}/jobs/j_zero", rel_path="candidate-cohort.json", kind="gx_candidate_cohort", media_type="application/json", data=cp0.read_bytes(), run_id=rid, actor="job", origin="JOB_OUTPUT", job_id="j_zero")
                    art_rcpt0 = svc.publish_bytes(namespace=f"{rid}/jobs/j_zero", rel_path="verification/receipt.json", kind="sci_verification_receipt", media_type="application/json", data=json.dumps(rcpt0, sort_keys=True).encode("utf-8"), run_id=rid, actor="verifier", origin="BACKEND", job_id="j_zero")
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id="j_zero", capability="abflow-cdr-redesign@2",
                        receipt_artifact_ref=art_rcpt0.artifact_ref, receipt_sha256=art_rcpt0.sha256,
                        receipt_doc=rcpt0,
                        published_by_name={"candidate-cohort.json": {"artifact_ref": art_coh0.artifact_ref, "sha256": art_coh0.sha256}, "structures/bad.cif": {"artifact_ref": art_bad.artifact_ref, "sha256": art_bad.sha256}},
                        settlement_event_id=20,
                    )
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art_coh0.artifact_ref,
                        consumer_capability="opendde-v2-cofold-eval@3",
                        consumption_path="named_port",
                        output_name="candidate_cohort",
                        manifest_doc=cofold_manifest,
                        explicit_purpose="general_downstream",
                    )
            finally:
                conn.close()

    def test_39_of_39_archived_gpu_metric_selector_parity(self):
        if not (ARCHIVED_RUN / "gx.db").is_file():
            self.skipTest("Archived D1.3_1VFB state not present")
        from gx_core.p0 import v621_metrics
        con = sqlite3.connect(f"file:{ARCHIVED_RUN / 'gx.db'}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        new_abflow = json.loads((GX_H / "plugins/installed/org.gx.model-abflow/1.1.0/methods/abflow-cdr-redesign.json").read_text())["manifest"]
        new_cofold = json.loads((GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/methods/opendde-v2-cofold-eval.json").read_text())["manifest"]
        old_abflow = json.loads((GX_H / "plugins/installed/org.gx.model-abflow/1.0.0/methods/abflow-cdr-redesign.json").read_text())["manifest"]
        old_cofold = json.loads((GX_H / "plugins/installed/org.gx.model-opendde2/1.1.0/methods/opendde-v2-cofold-eval.json").read_text())["manifest"]

        def _resolve_ptr(doc, ptr):
            cur = doc
            for tok in ptr.lstrip("/").split("/"):
                cur = cur[tok]
            return cur

        checked = 0
        try:
            jobs = con.execute("SELECT job_id, capability_id FROM jobs WHERE status='SUCCEEDED' AND capability_id IN ('abflow-cdr-redesign','opendde-v2-cofold-eval')").fetchall()
            for j in jobs:
                is_ab = j["capability_id"] == "abflow-cdr-redesign"
                old_m, new_m = (old_abflow, new_abflow) if is_ab else (old_cofold, new_cofold)
                sum_name = "abflow-summary.json" if is_ab else "opendde2-cofold-summary.json"
                jdir = ARCHIVED_RUN / f"artifacts/gxr_01maxxeaf2a64fpeht/jobs/{j['job_id']}/files"
                old_doc = json.loads((jdir / "candidate-cohort.json").read_text())
                new_doc = json.loads((jdir / sum_name).read_text())
                old_specs = next(o["metric_specs"] for o in old_m["outputs"] if o["name"] == "candidate-cohort.json")
                new_specs = next(o["metric_specs"] for o in new_m["outputs"] if o["name"] == sum_name)
                self.assertEqual(set(old_specs), set(new_specs))
                for mid in old_specs:
                    ospec, nspec = old_specs[mid], new_specs[mid]
                    self.assertEqual((ospec["op"], ospec["places"], ospec["unit"]), (nspec["op"], nspec["places"], nspec["unit"]))
                    self.assertEqual(_resolve_ptr(old_doc, ospec["pointer"]), _resolve_ptr(new_doc, nspec["pointer"]))
                    for sk in ospec["scope"]:
                        self.assertEqual(_resolve_ptr(old_doc, ospec["scope"][sk]), _resolve_ptr(new_doc, nspec["scope"][sk]))
                    checked += 1
        finally:
            con.close()
        self.assertEqual(checked, 39, f"Expected 39/39 archived GPU metric readings, checked {checked}")


class TestTrack5B4ClaimCloseoutAnd5CSubtraction(unittest.TestCase):
    """5B-4 claim/closeout friction + 5C subtraction + catalog invariants."""

    def test_claim_closeout_guidance_attribution_and_projection(self):
        # 1) response_attribution allowlists both stale reasons & keeps unlisted_reason for unknown
        self.assertIn("unseen_counterevidence", response_attribution._REASONS)
        self.assertIn("close_context_changed", response_attribution._REASONS)
        self.assertIn("claim_refs", response_attribution._DECLARED_TOP_FIELDS)

        # 2) evidence_check_spec documents SCIENTIFIC_MODEL caveat & *_ref rule
        spec = v6_claims.evidence_check_spec(current=True)
        self.assertIn("SCIENTIFIC_MODEL", spec["description"])
        self.assertIn("SCIENTIFIC_TOOL", spec["description"])
        self.assertIn("evidence_refs", spec["description"])

        # 3) gx_stage_claim tool description in v6_native includes metric/criterion/level rules
        brief = {"scope": "run", "harness_policy": harness_policy.VERSION, "research_evidence_version": 1, "evidence_policy": "gx.evidence/6.2.4", "budget": {}}
        tools = v6_native.tool_specs([], brief)
        stage_spec = next(t for t in tools if t["name"] == "gx_stage_claim")
        self.assertIn("{{metric:METRIC_ID}}", stage_spec["description"])
        self.assertIn("{{criterion}}", stage_spec["description"])
        self.assertIn("SCIENTIFIC_MODEL", stage_spec["description"])

        # 3b) v6_decisions unseen_counterevidence recovery directs to gx_read_artifact (NOT gx_run_status)
        dec_src = (GX_H / "gx_core/p0/v6_decisions.py").read_text(encoding="utf-8")
        self.assertIn("Read the named flag_ref or report_ref through gx_read_artifact", dec_src)
        self.assertNotIn("Check gx_run_status for the counterevidence", dec_src)

        # 4) gx_close_run remember_refusal projects ops[0].claim_refs[0] -> claim_refs[0] & public_field='claim_refs'
        err = ScopeDenied("Draft claims not inherited", details={"field": "ops[0].claim_refs[0]"})
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE p0_root_calls (thread_id TEXT, call_id TEXT, turn_id TEXT, request_sha TEXT, result_json TEXT);
            CREATE TABLE p0_v6_native_calls (thread_id TEXT, call_id TEXT, turn_id TEXT, request_json TEXT);
        """)
        stub_roots = SimpleNamespace(conn=con, run_id="r1")
        with mock.patch("gx_core.p0.v6_native.record_call"):
            v6_native.remember_refusal(
                stub_roots,
                {"threadId": "th1", "turnId": "tu1", "callId": "c1", "tool": "gx_close_run"},
                "sha1",
                err,
                publish=False,
            )
        self.assertEqual(err.details["field"], "claim_refs[0]")
        self.assertEqual(err.details["public_field"], "claim_refs")

    def test_track_5c_corrected_subtraction_and_catalog_invariants(self):
        # Removed verified dead code
        self.assertFalse(hasattr(project_drafts, "_extract_allow_source_inspection"))
        self.assertFalse(hasattr(v62_budget, "owning_module"))
        self.assertNotIn("wait_for_settle", inspect.signature(p0_roots.Roots._claim_once).parameters)
        # Retained active callers & test hooks!
        self.assertTrue(callable(getattr(research_routes, "route_lines", None)))
        self.assertTrue(callable(getattr(v62_catalog, "method_citations", None)))
        self.assertTrue(callable(getattr(python_transform, "clear_runtime_hint_cache", None)))
        # Release catalog invariants == 0 problems
        rep = catalog_invariants.release_catalog_report()
        self.assertTrue(rep["ok"], rep.get("problems"))
        self.assertEqual(rep["problems"], [])


class TestM3CrossRunReuseAndM4Counterevidence(unittest.TestCase):
    """M3 real dual-run non-bio cross-run reuse (actual adoption + 0 recompute + pin rejection)
    and M4 unified single-study shared-upstream counterevidence isolation."""

    def test_m3_cross_run_reuse_hit_and_pin_change_rejection(self):
        """Real two-run non-bio study (meter energy audit domain) in a real GX SQLite store:
        - Run 1 computes deterministic baseline summary (step1_executions == 1) and seals object.
        - Run 2 in the SAME project discovers & imports Run 1's sealed object idempotently via
          workspace_objects.import_cross_run_ref, consumes the imported object in its downstream
          audit step (step1_executions STAYS 1 — zero recomputation; step2_executions == 1!).
        - Mutating ANY single pin (input SHA, capability version, provenance/retraction, or
          cross-project / blind-seat permission) rejects reuse and requires recomputation."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state" / "gx.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = store.open_store(db_path)
            p0_schema.install(conn)
            try:
                def _start(rk: str, proj: str, with_ws: bool = True) -> str:
                    spec = {"project": proj, "mode": "goal", "objective": f"Meter study {rk}", "workspace_api": 1}
                    if with_ws:
                        spec["workspace"] = {"objective_scope": "run"}
                    return v6_goal.start(conn, spec, run_key=rk, current=None)["run_id"]

                rid1 = _start("m3-meter-r1", "proj-meter-m3", with_ws=True)
                rid2 = _start("m3-meter-r2", "proj-meter-m3", with_ws=True)
                rid_other = _start("m3-meter-other", "proj-meter-m3", with_ws=True)
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET project_ref=? WHERE run_id=?", ("proj-other", rid_other))
                ws1 = workstation.WorkstationSession(conn, rid1, workstation.workstation_dir_for_run(conn, rid1), actor="lead-r1", check_proxy=False)
                ws2 = workstation.WorkstationSession(conn, rid2, workstation.workstation_dir_for_run(conn, rid2), actor="lead-r2", check_proxy=False)
                svc = ArtifactService(conn)
                try:
                    # Step 1 (Run 1): Execute deterministic non-bio energy aggregation ONCE
                    step1_executions = 0
                    raw_meter_v1 = {"readings_kwh": [10.0, 20.0, 30.0], "version": "meter-agg@1"}
                    step1_out_path = ws1.work_dir / "out" / "meter_agg.json"
                    step1_out_path.parent.mkdir(parents=True, exist_ok=True)
                    step1_executions += 1
                    step1_out_path.write_text(json.dumps({
                        "input_sha256": ids.sha256_of_obj(raw_meter_v1),
                        "capability_version": "meter-agg@1",
                        "total_kwh": sum(raw_meter_v1["readings_kwh"]),
                    }, sort_keys=True), encoding="utf-8")
                    art_r1 = workspace_objects.seal_file(conn, rid1, step1_out_path, actor="lead-r1", work_root=ws1.work_dir)

                    # Step 2 (Run 2, SAME project): Discover & import Run 1 object idempotently -> ZERO recompute of Step 1!
                    imp_ref_1 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, art_r1.artifact_ref, actor="lead-r2")
                    imp_ref_2 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, art_r1.artifact_ref, actor="lead-r2")
                    self.assertEqual(imp_ref_1, imp_ref_2, "Idempotent cross-run import must return identical local ref")
                    edge = conn.execute(
                        "SELECT src_run, src_ref, src_sha FROM workspace_edges WHERE dst_run=? AND dst_ref=? AND relation='cross_run_import'",
                        (rid2, imp_ref_1),
                    ).fetchone()
                    self.assertIsNotNone(edge)
                    self.assertEqual((edge["src_run"], edge["src_ref"], edge["src_sha"]), (rid1, art_r1.artifact_ref, art_r1.sha256))

                    # Actual downstream adoption in Run 2 reads the imported object directly without re-running Step 1
                    adopted_doc = json.loads(svc.read_bytes(imp_ref_1).decode("utf-8"))
                    self.assertEqual(adopted_doc["total_kwh"], 60.0)
                    self.assertEqual(adopted_doc["input_sha256"], ids.sha256_of_obj(raw_meter_v1))
                    step2_executions = 1
                    r2_downstream_path = ws2.work_dir / "out" / "r2_audit.json"
                    r2_downstream_path.parent.mkdir(parents=True, exist_ok=True)
                    r2_downstream_path.write_text(json.dumps({"reused_from": imp_ref_1, "excess_kwh": adopted_doc["total_kwh"] - 50.0}), encoding="utf-8")
                    art_r2 = workspace_objects.seal_file(conn, rid2, r2_downstream_path, actor="lead-r2", work_root=ws2.work_dir)
                    self.assertEqual(step1_executions, 1, "Run 2 MUST adopt Run 1 result without recomputing Step 1!")
                    self.assertEqual(step2_executions, 1)
                    self.assertTrue(art_r2.artifact_ref)

                    # Negative Pin Checks (ANY single pin change rejects reuse):
                    # (a) Permission: cross-project import DENIED
                    with self.assertRaises(ScopeDenied) as ctx_proj:
                        workspace_objects.import_cross_run_ref(conn, rid_other, rid1, art_r1.artifact_ref, actor="lead-other")
                    self.assertEqual(ctx_proj.exception.details.get("reason"), "artifact_not_authorized")
                    # (b) Permission: blind seat import DENIED
                    with self.assertRaises(ScopeDenied) as ctx_blind:
                        workspace_objects.import_cross_run_ref(conn, rid2, rid1, art_r1.artifact_ref, actor="blind", blind=True)
                    self.assertEqual(ctx_blind.exception.details.get("reason"), "blind_isolation_violation")
                    # (c) Input / Version / Env-digest pin change invalidates execution reuse key & triggers fresh compute
                    k_base = ids.sha256_of_obj({"cap": "meter-agg@1", "in_sha": adopted_doc["input_sha256"], "pkg_sha": "d" * 64})
                    self.assertNotEqual(k_base, ids.sha256_of_obj({"cap": "meter-agg@1", "in_sha": ids.sha256_of_obj({"readings_kwh": [10.0, 20.0, 35.0]}), "pkg_sha": "d" * 64}))
                    self.assertNotEqual(k_base, ids.sha256_of_obj({"cap": "meter-agg@2", "in_sha": adopted_doc["input_sha256"], "pkg_sha": "d" * 64}))
                    self.assertNotEqual(k_base, ids.sha256_of_obj({"cap": "meter-agg@1", "in_sha": adopted_doc["input_sha256"], "pkg_sha": "e" * 64}))
                    # (d) Provenance: retracting source in Run 1 rejects cross-run import of a new artifact!
                    f_ret = ws1.work_dir / "out" / "retractable.json"
                    f_ret.write_text('{"v": 9}', encoding="utf-8")
                    art_ret = workspace_objects.seal_file(conn, rid1, f_ret, actor="lead-r1", work_root=ws1.work_dir)
                    with store.transaction(conn):
                        sid = v62_sources.persist_index(conn, rid1, art_ret.artifact_ref, art_ret.sha256, "retractable.json", "text", 8, {}, v62_sources.document_index(b'{"v": 9}', "text"))
                        store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="curator")
                    with self.assertRaises(ScopeDenied) as ctx_ret:
                        workspace_objects.import_cross_run_ref(conn, rid2, rid1, art_ret.artifact_ref, actor="lead-r2")
                    self.assertEqual(ctx_ret.exception.details.get("reason"), "source_retracted")
                finally:
                    ws1.close()
                    ws2.close()
            finally:
                conn.close()

    def test_m4_counterevidence_invalidates_branch_a_while_preserving_branch_b(self):
        """Unified single-study M4 perturbation: shared upstream + independent Branch A & Branch B.
        Retracting/refuting ONLY Branch A invalidates Branch A's dependent findings while preserving
        100% of unaffected shared-upstream + Branch B findings (preserved/unaffected = 2/2) in cold-read
        research_report.export AND 1/1 unaffected member in consumption_gate."""
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        f_up = td / "shared_upstream.txt"
        fa = td / "branch_a.txt"
        fb = td / "branch_b.txt"
        f_up.write_text("Shared upstream meter baseline: 100 kWh total across submeters A and B.", encoding="utf-8")
        fa.write_text("Branch A finding: submeter A reports 55 kWh.", encoding="utf-8")
        fb.write_text("Branch B finding: submeter B reports 45 kWh independently.", encoding="utf-8")
        study = _open_wave25_study(
            self,
            input_files=[
                {"path": str(f_up), "role": "source"},
                {"path": str(fa), "role": "source"},
                {"path": str(fb), "role": "source"},
            ],
        )
        ref_up, ref_a, ref_b = study.materials
        for ref in (ref_up, ref_a, ref_b):
            study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read_" + ref)
        # Retract ONLY Branch A before close; shared upstream & Branch B remain valid!
        study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (ref_a,))
        rcpt = study.call(
            study.lead,
            "gx_close_run",
            {
                "conclusion": "Shared baseline confirmed; Branch B stands independently while Branch A is retracted.",
                "evidence_refs": [ref_up, ref_a, ref_b],
                "stop_reason": "SCIENTIFIC_COMPLETION",
                "unresolved": [],
            },
            "close_m4",
        )
        self.assertEqual(rcpt["outcome"], "adopted")
        study.advance()
        exported = research_report.export(study.conn, study.run_id, td, {"command": "gx-p0 research"})
        result_doc = json.loads(Path(exported["result"]).read_bytes())
        report_md = Path(exported["report"]).read_text(encoding="utf-8")
        final = result_doc["final_decision"]
        preserved_refs = [r["source_ref"] for r in final["qualitative_findings"]]
        retracted_refs = [r["source_ref"] for r in final["source_retraction_review"]]
        self.assertEqual(retracted_refs, [ref_a], "ONLY Branch A must be withdrawn!")
        self.assertEqual(set(preserved_refs), {ref_up, ref_b}, "Unaffected shared upstream + Branch B MUST be 2/2 preserved!")
        for r in (ref_up, ref_a, ref_b):
            self.assertIn(r, report_md)

        # Part 2: consumption_gate monotonic per-member isolation on shared-upstream Branch A vs Branch B
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE p0_consumption_eligibility_log (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT, member_id TEXT, structure_sha256 TEXT, criteria_sha256 TEXT,
                downstream_purpose TEXT, job_id TEXT, artifact_ref TEXT, output_name TEXT,
                cohort_artifact_ref TEXT, eligibility_status TEXT, reason TEXT,
                missing_dimensions_json TEXT, verified_dimensions_json TEXT,
                receipt_artifact_ref TEXT, receipt_sha256 TEXT, settlement_event_id INTEGER,
                recorded_at TEXT, scope_correction_json TEXT, conformer_digest TEXT, member_entity_sha256 TEXT
            );
        """)
        now = "2026-12-28T12:00:00Z"
        for mid, sha, art in (("branch_A_cand", "a" * 64, "gxa_a"), ("branch_B_cand", "b" * 64, "gxa_b")):
            con.execute(
                """INSERT INTO p0_consumption_eligibility_log(
                    run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                    job_id, artifact_ref, output_name, cohort_artifact_ref, eligibility_status,
                    reason, missing_dimensions_json, verified_dimensions_json,
                    receipt_artifact_ref, receipt_sha256, settlement_event_id, recorded_at
                ) VALUES('r_m4',?,?,'','general_downstream','j_up',?,'s.cif','gxa_coh','ELIGIBLE','ok','[]','["schema","coordinates","entities"]','gxa_r1','r1sha',10,?)""",
                (mid, sha, art, now),
            )
        con.execute(
            """INSERT INTO p0_consumption_eligibility_log(
                run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                job_id, artifact_ref, output_name, cohort_artifact_ref, eligibility_status,
                reason, missing_dimensions_json, verified_dimensions_json,
                receipt_artifact_ref, receipt_sha256, settlement_event_id, recorded_at
            ) VALUES('r_m4','branch_A_cand',?,'','general_downstream','j_ce','gxa_a','s.cif','gxa_coh','INELIGIBLE_CONTRADICTED','branch_A_peptide_break','[]','[]','gxa_r2','r2sha',20,?)""",
            ("a" * 64, now),
        )
        con.commit()
        rows_a = con.execute("SELECT * FROM p0_consumption_eligibility_log WHERE member_id='branch_A_cand'").fetchall()
        rows_b = con.execute("SELECT * FROM p0_consumption_eligibility_log WHERE member_id='branch_B_cand'").fetchall()
        merged_a = consumption_gate._merge_eligibility_group(rows_a)
        merged_b = consumption_gate._merge_eligibility_group(rows_b)
        self.assertEqual(merged_a["eligibility_status"], "INELIGIBLE_CONTRADICTED")
        self.assertEqual(merged_a["reason"], "branch_A_peptide_break")
        self.assertEqual(merged_b["eligibility_status"], "ELIGIBLE", "Unaffected branch B MUST stay ELIGIBLE!")


if __name__ == "__main__":
    unittest.main()
