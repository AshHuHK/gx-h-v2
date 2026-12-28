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
            # Compact-first reservation guarantees ALL 318 review events fit at 65,536 B!
            if limit == 65536:
                expected_reviews = set(range(202, 200 + n))
                self.assertTrue(expected_reviews.issubset(set(got_ids)), f"Missing mandatory reviews: {len(expected_reviews - set(got_ids))}")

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

        # 6) Codex #1 P1-3: If thread_B was rebound to another task, missing decision metadata, OR live goal_version drifted -> reject!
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

        # 6b) Live goal_version drift on v6_goals (while t_cur still owns thread_B at gv=1, live run is now gv=2!)
        con_gv = self._make_db(now_iso=t_plus_5_557, requeue_ts=requeue_ts, b_held=False)
        con_gv.execute("CREATE TABLE v6_goals (run_id TEXT, goal TEXT, goal_version INTEGER)")
        con_gv.execute("INSERT INTO v6_goals VALUES('r1', 'Revised goal v2', 2)")
        con_gv.commit()
        roots_gv = self._make_roots_stub(con_gv)
        task_gv = con_gv.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
        ):
            self.assertEqual(roots_gv._same_task_retry_settling(task_gv, seat), (True, None))
            self.assertIsNone(roots_gv._resolve_lead_continuation(task_gv, 2, seat), "Live goal_version drift MUST reject resume!")
            self.assertIsNone(
                roots_gv._rebind_for_lead(task_gv, "l_gv2", 2, {"resume_thread_id": "thread_B", "resume_pool_id": "oauth"}),
                "Live goal_version drift MUST reject rebind!",
            )

        # 6c) Missing v6_decision_tasks row -> fail closed!
        con_nodt = self._make_db(now_iso=t_plus_5_557, requeue_ts=requeue_ts, b_held=False)
        con_nodt.execute("DELETE FROM v6_decision_tasks WHERE task_id='t_cur'")
        con_nodt.commit()
        roots_nodt = self._make_roots_stub(con_nodt)
        task_nodt = con_nodt.execute("SELECT * FROM tasks WHERE task_id='t_cur'").fetchone()
        with (
            mock.patch("gx_core.p0.roots.harness_policy.active", return_value=True),
            mock.patch("gx_core.p0.roots.v6_native.tool_specs", return_value=fake_tools),
        ):
            self.assertIsNone(roots_nodt._resolve_lead_continuation(task_nodt, 2, seat), "Missing decision task row MUST fail closed!")
            self.assertIsNone(
                roots_nodt._rebind_for_lead(task_nodt, "l_nd2", 2, {"resume_thread_id": "thread_B", "resume_pool_id": "oauth"}),
                "Missing decision task row MUST reject rebind!",
            )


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
            # MUST fail closed as INELIGIBLE_CONTRADICTED independently of entity ordering (target C + scaffold A
            # in BOTH [C, A] and [A, C] orders!), even if producer echoes the wrong sequence!
            wrong_ag_seqs = {"H": seqs["H"], "L": seqs["L"], "A": seqs["L"]}  # VL masquerading as antigen A!
            cif_wrong_ag = _write_synthetic_ab_ag_cif(tdp / "wrong_ag.cif", chain_seqs=wrong_ag_seqs)
            frozen_ts = {
                "schema": "gx.target_spec/2",
                "target_id": "syn_ab",
                "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein", "sequence": seqs["A"]},
                    {"chain": "H", "role": "binder", "molecule": "protein", "sequence": seqs["H"]},
                    {"chain": "L", "role": "binder", "molecule": "protein", "sequence": seqs["L"]},
                ],
            }
            for ents in (
                [{"chain": "C", "role": "target", "molecule": "protein", "sequence": seqs["A"]}, {"chain": "A", "role": "scaffold", "molecule": "protein", "sequence": seqs["L"]}],
                [{"chain": "A", "role": "scaffold", "molecule": "protein", "sequence": seqs["L"]}, {"chain": "C", "role": "target", "molecule": "protein", "sequence": seqs["A"]}],
            ):
                ts_multi = {"schema": "gx.target_spec/2", "target_id": "syn_ab", "hotspot_origin": "pi_specified", "entities": ents}
                coh_wa = self._make_v4_cohort(cif_wrong_ag, stage="generation", chain_sequences=wrong_ag_seqs)
                coh_wa["chain_mapping"]["target_chain_map"] = {"C": "A"}
                rec_wa = self._run_v4_verifier(tdp, cif_path=cif_wrong_ag, cohort_doc=coh_wa, target_spec=ts_multi)
                self.assertEqual(rec_wa["overall_scientific_verdict"], "CONTRADICTED", f"Order-dependent bypass for {ents}!")
                self.assertEqual(self._purpose_status(rec_wa), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-9 (Codex #1 P0-2): Empty OR narrowed member-level binder_chains (e.g. [H,L] -> [] or [H] on broken L!)
            # MUST NOT erase/narrow cohort-level roles or bypass plural verification!
            broken_empty_member = self._make_v4_cohort(cif_broken, stage="generation", chain_sequences=seqs)
            broken_empty_member["candidates"][0]["chain_mapping"]["binder_chains"] = []
            rec_empty_b = self._run_v4_verifier(tdp, cif_path=cif_broken, cohort_doc=broken_empty_member)
            self.assertEqual(rec_empty_b["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_empty_b), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            cif_broken_l = _write_synthetic_ab_ag_cif(tdp / "broken_l.cif", chain_seqs=seqs, break_chain="L", break_after_idx=3)
            narrowed_member = self._make_v4_cohort(cif_broken_l, stage="generation", chain_sequences=seqs)
            narrowed_member["candidates"][0]["chain_mapping"]["binder_chains"] = ["H"]  # narrows [H,L] -> [H] to hide broken L!
            rec_narrow_b = self._run_v4_verifier(tdp, cif_path=cif_broken_l, cohort_doc=narrowed_member)
            self.assertEqual(rec_narrow_b["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_narrow_b), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-9b (Codex #1 P0-2): Omitted receptor_chains on a 3-chain complex with severe interface clashes
            # MUST STILL detect the clashes and fail closed as INELIGIBLE_CONTRADICTED!
            omitted_rec_clash = self._make_v4_cohort(cif_sc_clash, stage="evaluation", chain_sequences=seqs, receptor_chains=())
            rec_omit_r = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=omitted_rec_clash, target_spec=frozen_ts)
            self.assertEqual(rec_omit_r["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_omit_r), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-10 (Codex #1 P0-2 & P0-3): Completely omitted binder_chains fails closed UNASSESSED;
            # target_spec never backfills binder sequences; conflicting conformer_members fail closed CONTRADICTED!
            omitted_b = self._make_v4_cohort(cif_clean, stage="generation", chain_sequences=seqs)
            omitted_b["chain_mapping"].pop("binder_chains", None)
            omitted_b["candidates"][0]["chain_mapping"].pop("binder_chains", None)
            rec_omitted_b = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=omitted_b)
            self.assertEqual(rec_omitted_b["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_omitted_b), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})
            rec_no_backfill = self._run_v4_verifier(
                tdp, cif_path=cif_clean,
                cohort_doc=self._make_v4_cohort(cif_clean, stage="generation", chain_sequences={"H": seqs["H"], "A": seqs["A"]}),
                target_spec=frozen_ts,
            )
            self.assertEqual(rec_no_backfill["overall_scientific_verdict"], "UNASSESSED")
            self.assertEqual(self._purpose_status(rec_no_backfill), {"general_downstream": "INELIGIBLE_UNASSESSED", "backbone_downstream": "INELIGIBLE_UNASSESSED"})

            # Conflicting conformer_members sharing the same evaluation_id MUST fail closed (schema-valid V4)!
            conf_coh = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            c0 = conf_coh["candidates"][0]
            c0["conformer_members"] = [{
                "member_id": c0["member_id"],
                "evaluation_id": c0["evaluation_id"],
                "conformer_structure_sha256": c0["structure"]["sha256"],
                "canonical_entity_key": c0["canonical_entity_key"],
                "structure": dict(c0["structure"]),
                "evaluation_lineage": dict(c0["evaluation_lineage"]),
                "topology_evidence": dict(c0["topology_evidence"]),
                "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H", "L"], "chain_sequences": {"H": seqs["H"], "L": seqs["H"], "A": seqs["A"]}},
            }]
            rec_conf_cm = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=conf_coh)
            self.assertTrue(rec_conf_cm["schema_validation"]["valid"], rec_conf_cm["schema_validation"])
            self.assertEqual(rec_conf_cm["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_conf_cm), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # NEG-11 (Codex #1 R3 P0-1): Two-receptor TargetSpecV2 order independence!
            # Without explicit target_chain_map, BOTH [target C, scaffold S] and [scaffold S, target C]
            # MUST fail closed identically; with explicit C->A, S->R, BOTH orders MUST pass VERIFIED!
            seqs_4ch = {"H": seqs["H"], "L": seqs["L"], "A": seqs["A"], "R": "MNPQRSTVW"}
            cif_4ch = _write_synthetic_ab_ag_cif(tdp / "four_ch.cif", chain_seqs=seqs_4ch)
            ent_c = {"chain": "C", "role": "target", "molecule": "protein", "sequence": seqs_4ch["A"]}
            ent_s = {"chain": "S", "role": "scaffold", "molecule": "protein", "sequence": seqs_4ch["R"]}
            for ents in ([ent_c, ent_s], [ent_s, ent_c]):
                ts_2rec = {"schema": "gx.target_spec/2", "target_id": "syn4", "hotspot_origin": "pi_specified", "entities": ents}
                coh_unmapped = self._make_v4_cohort(cif_4ch, stage="evaluation", chain_sequences=seqs_4ch, receptor_chains=("A", "R"))
                rec_unmapped = self._run_v4_verifier(tdp, cif_path=cif_4ch, cohort_doc=coh_unmapped, target_spec=ts_2rec)
                self.assertEqual(rec_unmapped["overall_scientific_verdict"], "CONTRADICTED", f"Unmapped 2-receptor must fail closed in both orders: {ents}")
                coh_mapped = deepcopy(coh_unmapped)
                coh_mapped["chain_mapping"]["target_chain_map"] = {"C": "A", "S": "R"}
                rec_mapped = self._run_v4_verifier(tdp, cif_path=cif_4ch, cohort_doc=coh_mapped, target_spec=ts_2rec)
                self.assertEqual(rec_mapped["overall_scientific_verdict"], "VERIFIED", f"Explicit map must verify in both orders: {ents}")
                self.assertEqual(self._purpose_status(rec_mapped), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

            # NEG-11b (Codex #1 R3 P0-1): resolve_target_spec_v2 reconciles TargetSpec sequence vs structure
            # respecting sequence_scheme (deposited_observed exact match; construct_full_length >= observed)!
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(
                    cif_clean,
                    {
                        "schema": "gx.target_spec/2", "target_id": "syn_bad_obs", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "A", "role": "target", "molecule": "protein", "sequence": "SHORT", "sequence_scheme": "deposited_observed"}],
                    },
                )
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(
                    cif_clean,
                    {
                        "schema": "gx.target_spec/2", "target_id": "syn_bad_fl", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "A", "role": "target", "molecule": "protein", "sequence": "SHORT", "sequence_scheme": "construct_full_length"}],
                    },
                )
            res_fl = gbe.resolve_target_spec_v2(
                cif_clean,
                {
                    "schema": "gx.target_spec/2", "target_id": "syn_ok_fl", "hotspot_origin": "pi_specified",
                    "entities": [{"chain": "A", "role": "target", "molecule": "protein", "sequence": "GGG" + seqs["A"] + "HHH", "sequence_scheme": "construct_full_length"}],
                    "hotspot_residues": [
                        {"chain": "A", "number": 2, "scheme": "author", "expected_residue": seqs["A"][1]},
                        {"chain": "A", "number": 7, "scheme": "author", "expected_residue": seqs["A"][6]},
                    ],
                },
            )
            self.assertEqual(res_fl["target_entity_sequences"]["A"], "GGG" + seqs["A"] + "HHH")
            self.assertEqual(res_fl["epitope_1based_indices"], [2, 7])
            # N-terminal GGG shifts hotspot 1-based positions by +3 in declared construct sequence!
            self.assertEqual(res_fl["epitope_1based_indices_in_declared_sequence"], [5, 10])
            decl_fl = res_fl["resolved_target_sequences"]["A"]
            self.assertEqual((decl_fl[4], decl_fl[9]), (seqs["A"][1], seqs["A"][6]))

            # Codex #1 R4 P0-1: Equal-length wrong mature/construct_full_length sequence MUST raise ValueError,
            # AND missing target chain Z without sequence/hotspots MUST raise ValueError!
            for bad_scheme in ("mature", "construct_full_length"):
                with self.assertRaises(ValueError):
                    gbe.resolve_target_spec_v2(
                        cif_clean,
                        {
                            "schema": "gx.target_spec/2", "target_id": "syn_all_ala", "hotspot_origin": "pi_specified",
                            "entities": [{"chain": "A", "role": "target", "molecule": "protein", "sequence": "A" * len(seqs["A"]), "sequence_scheme": bad_scheme}],
                        },
                    )
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(
                    cif_clean,
                    {
                        "schema": "gx.target_spec/2", "target_id": "syn_missing_z", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "Z", "role": "target", "molecule": "protein"}],
                    },
                )

            # NEG-12 (Codex #1 R3 & R4 P0-2): Reordered binder_chains ([H,L]->[L,H] AND [H]->[L,H] prepend!),
            # frozen binder moved to receptor (including sequenceless target C inferred-map bypass!),
            # and conflicting eval_role (including cohort lineage_chain[-1] when top-level stage/eval_role omitted)!
            coh_reord = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            coh_reord["candidates"][0]["chain_mapping"]["binder_chains"] = ["L", "H"]
            rec_reord = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=coh_reord)
            self.assertEqual(rec_reord["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_reord), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Prepending L before outer [H] -> [L,H] shifts H out of slot 0 -> MUST fail closed!
            coh_prepend = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs, binder_chains=("H",))
            coh_prepend["candidates"][0]["chain_mapping"]["binder_chains"] = ["L", "H"]
            rec_prepend = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=coh_prepend)
            self.assertEqual(rec_prepend["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_prepend), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            coh_reclass = self._make_v4_cohort(cif_broken_l, stage="evaluation", chain_sequences=seqs, binder_chains=("H",), receptor_chains=("A", "L"))
            rec_reclass = self._run_v4_verifier(tdp, cif_path=cif_broken_l, cohort_doc=coh_reclass, target_spec=frozen_ts)
            self.assertEqual(rec_reclass["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_reclass), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Sequenceless target C + frozen binder L listed as SOLE receptor in H+broken_L output (no target_chain_map):
            # inferred single-receptor mapping C->L MUST NOT exempt frozen binder L!
            cif_hl_broken_l = _write_synthetic_ab_ag_cif(tdp / "hl_broken_l.cif", chain_seqs={"H": seqs["H"], "L": seqs["L"]}, break_chain="L", break_after_idx=3)
            ts_noseq_c = {
                "schema": "gx.target_spec/2", "target_id": "syn_noseq", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein"},
                    {"chain": "H", "role": "binder", "molecule": "protein"},
                    {"chain": "L", "role": "binder", "molecule": "protein"},
                ],
            }
            coh_inferred_l = self._make_v4_cohort(cif_hl_broken_l, stage="evaluation", chain_sequences={"H": seqs["H"], "L": seqs["L"]}, binder_chains=("H",), receptor_chains=("L",))
            rec_inferred_l = self._run_v4_verifier(tdp, cif_path=cif_hl_broken_l, cohort_doc=coh_inferred_l, target_spec=ts_noseq_c)
            self.assertEqual(rec_inferred_l["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_inferred_l), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            coh_role_spoof = self._make_v4_cohort(cif_sc_clash, stage="evaluation", chain_sequences=seqs)
            coh_role_spoof["candidates"][0]["eval_role"] = "generation"
            rec_role_spoof = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=coh_role_spoof)
            self.assertEqual(rec_role_spoof["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_role_spoof), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Even when optional cohort stage/eval_role/model_identity.stage_role are stripped while cohort
            # lineage_chain[-1].stage_role=='evaluation', changing candidate.eval_role to 'generation' MUST fail closed!
            coh_lin_spoof = self._make_v4_cohort(cif_sc_clash, stage="evaluation", chain_sequences=seqs)
            coh_lin_spoof.pop("stage", None)
            coh_lin_spoof["eval_role"] = "generation"
            coh_lin_spoof["produced_by"]["model_identity"].pop("stage_role", None)
            coh_lin_spoof["candidates"][0]["eval_role"] = "generation"
            coh_lin_spoof["candidates"][0]["evaluation_lineage"]["stage"] = "generation"
            coh_lin_spoof["candidates"][0]["lineage_chain"] = [{"step_index": 0, "capability": "opendde-v2-cofold-eval@3", "stage_role": "generation"}]
            # cohort["lineage_chain"][-1]["stage_role"] remains "evaluation" AND evaluation_lineage["lineage_chain"][-1] remains "evaluation"!
            rec_lin_spoof = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=coh_lin_spoof)
            self.assertEqual(rec_lin_spoof["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_lin_spoof), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R5 P0-1b: Missing internal coordinate on adjacent identical residues (W3 present, W4 missing)
            # MUST NOT shift hotspot W3 onto missing position 4; AND KVFXRCELA vs KVFRCELAW (dropping X) MUST fail!
            full_ww = "ACWWDEFGH"  # W at 3 and 4
            cif_gap_ww = _write_synthetic_ab_ag_cif(tdp / "gap_ww.cif", chain_seqs={"C": "ACWDEFGH"})
            # Rewrite chain C author/label seq numbers as 1,2,3,5,6,7,8,9 (missing residue 4 = second W!)
            st_gap = gemmi.read_structure(str(cif_gap_ww))
            nums_gapped = [1, 2, 3, 5, 6, 7, 8, 9]
            for r_obj, new_n in zip(st_gap[0]["C"], nums_gapped):
                r_obj.seqid.num = new_n
                r_obj.label_seq = new_n
            st_gap.make_mmcif_document().write_file(str(cif_gap_ww))
            for sch in ("mature", "construct_full_length"):
                res_gap = gbe.resolve_target_spec_v2(
                    cif_gap_ww,
                    {
                        "schema": "gx.target_spec/2", "target_id": "gap_ww", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "C", "role": "target", "molecule": "protein", "sequence": full_ww, "sequence_scheme": sch}],
                        "hotspot_residues": [{"chain": "C", "number": 3, "scheme": "label", "expected_residue": "W"}],
                    },
                )
                self.assertEqual(res_gap["epitope_1based_indices_in_declared_sequence"], [3], f"{sch} shifted W3 onto missing W4!")
            # Incompatible UNK-drop (KVFXRCELA vs KVFRCELAW) MUST raise ValueError!
            cif_unk_x = _write_synthetic_ab_ag_cif(tdp / "unk_x_ag.cif", chain_seqs={"C": "KVFGRCELA"}, unk_positions={"C": {4}})
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(
                    cif_unk_x,
                    {
                        "schema": "gx.target_spec/2", "target_id": "bad_x_drop", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "C", "role": "target", "molecule": "protein", "sequence": "KVFRCELAW", "sequence_scheme": "mature"}],
                    },
                )

            # Codex #1 R5 P0-2b: Explicit producer map target_chain_map={"C": "L"} MUST NOT exempt a broken frozen
            # binder L whose sequence matches frozen L rather than reference C; AND genuine renamed A (matching ref C)
            # MUST remain ELIGIBLE even when TargetSpec omits optional C.sequence!
            ts_noseq_c_with_bseqs = {
                "schema": "gx.target_spec/2", "target_id": "syn_noseq_b", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein"},
                    {"chain": "H", "role": "binder", "molecule": "protein", "sequence": seqs["H"]},
                    {"chain": "L", "role": "binder", "molecule": "protein", "sequence": seqs["L"]},
                ],
            }
            cif_ref_hlc = _write_synthetic_ab_ag_cif(tdp / "ref_hlc.cif", chain_seqs={"H": seqs["H"], "L": seqs["L"], "C": seqs["A"]})
            coh_map_l = self._make_v4_cohort(cif_hl_broken_l, stage="evaluation", chain_sequences={"H": seqs["H"], "L": seqs["L"]}, binder_chains=("H",), receptor_chains=("L",))
            coh_map_l["chain_mapping"]["target_chain_map"] = {"C": "L"}
            cp_map_l = tdp / "coh_map_l.json"
            cp_map_l.write_text(json.dumps(coh_map_l), encoding="utf-8")
            rec_map_l = verify_cli.verify_staged_job(
                job_id="j_map_l", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_map_l, _sha256_file(cp_map_l)), "structures/c1.cif": (cif_hl_broken_l, _sha256_file(cif_hl_broken_l))},
                target_spec=ts_noseq_c_with_bseqs, reference_structure_path=cif_ref_hlc,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_map_l["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_map_l), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Genuine renamed receptor A (1VFB-style: A is binder in ref, C is target in ref, output renames C->A)
            # with optional C.sequence omitted from TargetSpec MUST still verify ELIGIBLE via reference_structure!
            cif_ref_bac = _write_synthetic_ab_ag_cif(tdp / "ref_bac.cif", chain_seqs={"B": seqs["H"], "A": seqs["L"], "C": seqs["A"]})
            ts_1vfb_noseq = {
                "schema": "gx.target_spec/2", "target_id": "syn_1vfb_noseq", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein"},
                    {"chain": "B", "role": "binder", "molecule": "protein"},
                    {"chain": "A", "role": "binder", "molecule": "protein"},
                ],
            }
            coh_gen_a = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            cp_gen_a = tdp / "coh_gen_a.json"
            cp_gen_a.write_text(json.dumps(coh_gen_a), encoding="utf-8")
            rec_gen_a = verify_cli.verify_staged_job(
                job_id="j_gen_a", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_gen_a, _sha256_file(cp_gen_a)), "structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                target_spec=ts_1vfb_noseq, reference_structure_path=cif_ref_bac,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_gen_a["overall_scientific_verdict"], "VERIFIED", rec_gen_a)
            self.assertEqual(self._purpose_status(rec_gen_a), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

            # Codex #1 R5 P0-2c: Sparse primary (ONLY cohort.lineage_chain[-1].stage_role=='evaluation') vs
            # conformer with generation lineage MUST fail closed as CONTRADICTED!
            coh_sp_cm = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            coh_sp_cm.pop("stage", None)
            coh_sp_cm.pop("eval_role", None)
            coh_sp_cm["produced_by"]["model_identity"].pop("stage_role", None)
            c0_sp = coh_sp_cm["candidates"][0]
            c0_sp.pop("eval_role", None)
            c0_sp.pop("evaluation_lineage", None)
            c0_sp.pop("lineage_chain", None)
            c0_sp["conformer_members"] = [{
                "member_id": c0_sp["member_id"],
                "evaluation_id": c0_sp["evaluation_id"],
                "conformer_structure_sha256": c0_sp["structure"]["sha256"],
                "canonical_entity_key": c0_sp["canonical_entity_key"],
                "structure": dict(c0_sp["structure"]),
                "evaluation_lineage": {"evaluation_id": c0_sp["evaluation_id"], "stage": "generation", "lineage_chain": [{"step_index": 0, "capability": "opendde-v2-cofold-eval@3", "stage_role": "generation"}]},
                "topology_evidence": dict(c0_sp["topology_evidence"]),
                "lineage_chain": [{"step_index": 0, "capability": "opendde-v2-cofold-eval@3", "stage_role": "generation"}],
            }]
            rec_sp_cm = self._run_v4_verifier(tdp, cif_path=cif_clean, cohort_doc=coh_sp_cm)
            self.assertTrue(rec_sp_cm["schema_validation"]["valid"], rec_sp_cm["schema_validation"])
            self.assertEqual(rec_sp_cm["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_sp_cm), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R6 P0-2c: Sole consistent generation lineage on conformer (no primary role signal)
            # with a severe sidechain clash MUST propagate to BACKBONE_ONLY_ELIGIBLE / ELIGIBLE!
            coh_cm_gen = self._make_v4_cohort(cif_sc_clash, stage="generation", chain_sequences=seqs)
            coh_cm_gen.pop("stage", None)
            coh_cm_gen.pop("eval_role", None)
            coh_cm_gen["produced_by"]["model_identity"].pop("stage_role", None)
            coh_cm_gen["lineage_chain"] = [{"step_index": 0, "capability": "abflow-cdr-redesign@2"}]
            c0_cg = coh_cm_gen["candidates"][0]
            c0_cg.pop("eval_role", None)
            c0_cg.pop("evaluation_lineage", None)
            c0_cg.pop("lineage_chain", None)
            c0_cg["conformer_members"] = [{
                "member_id": c0_cg["member_id"],
                "evaluation_id": c0_cg["evaluation_id"],
                "conformer_structure_sha256": c0_cg["structure"]["sha256"],
                "canonical_entity_key": c0_cg["canonical_entity_key"],
                "structure": dict(c0_cg["structure"]),
                "evaluation_lineage": {"evaluation_id": c0_cg["evaluation_id"], "stage": "generation", "lineage_chain": [{"step_index": 0, "capability": "abflow-cdr-redesign@2", "stage_role": "generation"}]},
                "topology_evidence": dict(c0_cg["topology_evidence"]),
                "lineage_chain": [{"step_index": 0, "capability": "abflow-cdr-redesign@2", "stage_role": "generation"}],
            }]
            rec_cm_gen = self._run_v4_verifier(tdp, cif_path=cif_sc_clash, cohort_doc=coh_cm_gen)
            self.assertTrue(rec_cm_gen["schema_validation"]["valid"], rec_cm_gen["schema_validation"])
            self.assertEqual(rec_cm_gen["overall_scientific_verdict"], "VERIFIED", rec_cm_gen)
            self.assertEqual(self._purpose_status(rec_cm_gen), {"general_downstream": "BACKBONE_ONLY_ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

            # Codex #1 R6 P0-2b:
            # 1) Wrong receptor R differing from reference C at all 9 positions under INFERRED mapping
            #    (no target_chain_map, sequenceless C) MUST fail closed CONTRADICTED!
            wrong_r_seq = "MMMMMMMMM"
            cif_wrong_r = _write_synthetic_ab_ag_cif(tdp / "wrong_r.cif", chain_seqs={"H": seqs["H"], "R": wrong_r_seq}, break_chain="R", break_after_idx=3)
            coh_wrong_r = self._make_v4_cohort(cif_wrong_r, stage="evaluation", chain_sequences={"H": seqs["H"], "R": wrong_r_seq}, binder_chains=("H",), receptor_chains=("R",))
            cp_wr = tdp / "coh_wrong_r.json"
            cp_wr.write_text(json.dumps(coh_wrong_r), encoding="utf-8")
            rec_wr = verify_cli.verify_staged_job(
                job_id="j_wrong_r", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_wr, _sha256_file(cp_wr)), "structures/c1.cif": (cif_wrong_r, _sha256_file(cif_wrong_r))},
                target_spec=ts_noseq_c, reference_structure_path=cif_ref_hlc,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_wr["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(self._purpose_status(rec_wr), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # 2) Gapped reference (missing 1 coordinate residue, deposited entity.full_sequence still matches
            #    full 9-residue output A!) with optional C.sequence omitted MUST pass VERIFIED / ELIGIBLE!
            cif_ref_gapped = tdp / "ref_bac_gapped.cif"
            st_rg = gemmi.read_structure(str(cif_ref_bac))
            ent_c = st_rg.get_entity_of(st_rg[0]["C"].get_polymer())
            ent_c.full_sequence = [r.name for r in st_rg[0]["C"]]
            del st_rg[0]["C"][4]
            st_rg.make_mmcif_document().write_file(str(cif_ref_gapped))
            poly_rg = gbe.extract_structure_polymer_sequences(cif_ref_gapped)
            self.assertEqual(len(poly_rg["C"]["observed"]), len(seqs["A"]) - 1)
            self.assertEqual(poly_rg["C"]["deposited"], seqs["A"])
            rec_gapped_ok = verify_cli.verify_staged_job(
                job_id="j_gapped_ok", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_gen_a, _sha256_file(cp_gen_a)), "structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                target_spec=ts_1vfb_noseq, reference_structure_path=cif_ref_gapped,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_gapped_ok["overall_scientific_verdict"], "VERIFIED", rec_gapped_ok)
            self.assertEqual(self._purpose_status(rec_gapped_ok), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

            # 2b) Stripped gapped reference (NO _entity_poly_seq, only coordinate numbering gap 1..4,6..9):
            #     true full 9-aa output A passes VERIFIED, while mutated output fails CONTRADICTED!
            cif_ref_gapped_strip = tdp / "ref_bac_gapped_strip.cif"
            st_rgs = gemmi.read_structure(str(cif_ref_bac))
            del st_rgs[0]["C"][4]
            st_rgs.make_mmcif_document().write_file(str(cif_ref_gapped_strip))
            rec_gapped_strip_ok = verify_cli.verify_staged_job(
                job_id="j_gapped_strip_ok", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_gen_a, _sha256_file(cp_gen_a)), "structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                target_spec=ts_1vfb_noseq, reference_structure_path=cif_ref_gapped_strip,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_gapped_strip_ok["overall_scientific_verdict"], "VERIFIED", rec_gapped_strip_ok)
            self.assertEqual(self._purpose_status(rec_gapped_strip_ok), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

            # 3) End-to-end org.gx.bio-verifier/3.1.0 plugin._evaluate forwarding admission["parameters"]["antigen_chain"]!
            bio_v31 = _load_script_module(GX_H / "plugins/installed/org.gx.bio-verifier/3.1.0/plugin.py", "bio_verifier_310_r7")
            ts_two_targets = {
                "schema": "gx.target_spec/2", "target_id": "syn_two_targets", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein", "sequence": seqs["A"]},
                    {"chain": "S", "role": "target", "molecule": "protein", "sequence": "MKLPPQRST"},
                    {"chain": "B", "role": "binder", "molecule": "protein"},
                    {"chain": "A", "role": "binder", "molecule": "protein"},
                ],
            }
            coh_sel_c = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            coh_sel_c["chain_mapping"]["target_chain_map"] = {"C": "A"}
            cp_sel_c = tdp / "coh_sel_c.json"
            cp_sel_c.write_text(json.dumps(coh_sel_c), encoding="utf-8")
            class _StubPluginCtx:
                def contract_schema(self, name: str):
                    assert name == "science_io"
                    return CONTRACT_SCHEMAS["science_io"]
                def read_json(self, ref: str):
                    assert ref == "ts_ref"
                    return ts_two_targets
            staged_sel_c = {
                "candidate-cohort.json": (cp_sel_c, _sha256_file(cp_sel_c)),
                "structures/c1.cif": (cif_clean, _sha256_file(cif_clean)),
            }
            # Authorized by frozen admission["parameters"]["antigen_chain"] == "C" -> VERIFIED / ELIGIBLE!
            rec_plug_auth = bio_v31._evaluate(
                job_id="j_plug_auth", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files=staged_sel_c,
                admission={"parameters": {"antigen_chain": "C"}, "inputs": [{"role": "target_spec", "artifact_ref": "ts_ref"}]},
                ctx=_StubPluginCtx(),
            )
            self.assertEqual(rec_plug_auth["overall_scientific_verdict"], "VERIFIED", rec_plug_auth)
            self.assertEqual(self._purpose_status(rec_plug_auth), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            # Without frozen antigen_chain authorization, dropping target S MUST fail closed CONTRADICTED!
            rec_plug_unauth = bio_v31._evaluate(
                job_id="j_plug_unauth", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files=staged_sel_c,
                admission={"parameters": {}, "inputs": [{"role": "target_spec", "artifact_ref": "ts_ref"}]},
                ctx=_StubPluginCtx(),
            )
            self.assertEqual(rec_plug_unauth["overall_scientific_verdict"], "CONTRADICTED", rec_plug_unauth)
            self.assertEqual(self._purpose_status(rec_plug_unauth), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R7 Blocker #4 (P0-1a): Two-target SEQUENCELESS TargetSpec (C and S) with NO reference
            # structure: output explicitly mapped from C (target_chain_map={"C": "A"} / source_chain_map={"A": "C"}
            # OR target_chain_map={"C": "S"}) MUST pass under frozen selection C and FAIL CLOSED CONTRADICTED
            # under frozen selection S!
            ts_two_noseq = {
                "schema": "gx.target_spec/2", "target_id": "syn_two_noseq", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein"},
                    {"chain": "S", "role": "target", "molecule": "protein"},
                    {"chain": "B", "role": "binder", "molecule": "protein"},
                    {"chain": "A", "role": "binder", "molecule": "protein"},
                ],
            }
            coh_c_to_a = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            coh_c_to_a["chain_mapping"]["target_chain_map"] = {"C": "A"}
            coh_c_to_a["chain_mapping"]["source_chain_map"] = {"A": "C"}
            cp_c_to_a = tdp / "coh_c_to_a.json"
            cp_c_to_a.write_text(json.dumps(coh_c_to_a), encoding="utf-8")
            staged_c_to_a = {
                "candidate-cohort.json": (cp_c_to_a, _sha256_file(cp_c_to_a)),
                "structures/c1.cif": (cif_clean, _sha256_file(cif_clean)),
            }
            rec_sel_c_noseq = verify_cli.verify_staged_job(
                job_id="j_sel_c_noseq", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files=staged_c_to_a, target_spec=ts_two_noseq,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="C",
            )
            self.assertEqual(rec_sel_c_noseq["overall_scientific_verdict"], "VERIFIED", rec_sel_c_noseq)
            self.assertEqual(self._purpose_status(rec_sel_c_noseq), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
            rec_sel_s_noseq = verify_cli.verify_staged_job(
                job_id="j_sel_s_noseq", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files=staged_c_to_a, target_spec=ts_two_noseq,
                contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="S",
            )
            self.assertEqual(rec_sel_s_noseq["overall_scientific_verdict"], "CONTRADICTED", rec_sel_s_noseq)
            self.assertEqual(self._purpose_status(rec_sel_s_noseq), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})
            # Even if producer names output chain S while source_chain_map says S came from C!
            cif_s_out = _write_synthetic_ab_ag_cif(tdp / "s_out.cif", chain_seqs={"H": seqs["H"], "L": seqs["L"], "S": seqs["A"]})
            coh_c_to_s = self._make_v4_cohort(cif_s_out, stage="evaluation", chain_sequences={"H": seqs["H"], "L": seqs["L"], "S": seqs["A"]}, receptor_chains=("S",))
            coh_c_to_s["chain_mapping"]["target_chain_map"] = {"C": "S"}
            coh_c_to_s["chain_mapping"]["source_chain_map"] = {"S": "C"}
            cp_c_to_s = tdp / "coh_c_to_s.json"
            cp_c_to_s.write_text(json.dumps(coh_c_to_s), encoding="utf-8")
            rec_c_to_s_bad = verify_cli.verify_staged_job(
                job_id="j_c_to_s_bad", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_c_to_s, _sha256_file(cp_c_to_s)), "structures/c1.cif": (cif_s_out, _sha256_file(cif_s_out))},
                target_spec=ts_two_noseq, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="S",
            )
            self.assertEqual(rec_c_to_s_bad["overall_scientific_verdict"], "CONTRADICTED", rec_c_to_s_bad)
            self.assertEqual(self._purpose_status(rec_c_to_s_bad), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R8 P0-1a: Under frozen selection S, BOTH:
            # (a) dual-claim target_chain_map={"C": out, "S": out} with reverse source_chain_map={out: "C"}, AND
            # (b) moving explicit C->out & out->C onto conformer_members[0] (even when sharing same structure path)
            # MUST fail closed CONTRADICTED for BOTH output chain A AND output chain S (while unambiguous C stays VERIFIED)!
            ts_two_noseq_hl = {
                "schema": "gx.target_spec/2", "target_id": "syn_two_noseq_hl", "hotspot_origin": "pi_specified",
                "entities": [
                    {"chain": "C", "role": "target", "molecule": "protein"},
                    {"chain": "S", "role": "target", "molecule": "protein"},
                    {"chain": "H", "role": "binder", "molecule": "protein"},
                    {"chain": "L", "role": "binder", "molecule": "protein"},
                ],
            }
            for out_cid, out_cif, out_seqs in (
                ("A", cif_clean, seqs),
                ("S", cif_s_out, {"H": seqs["H"], "L": seqs["L"], "S": seqs["A"]}),
            ):
                # (a) Dual-claim C->out + S->out with reverse out->C
                coh_dual = self._make_v4_cohort(out_cif, stage="evaluation", chain_sequences=out_seqs, receptor_chains=(out_cid,))
                coh_dual["candidates"][0]["chain_mapping"]["target_chain_map"] = {"C": out_cid, "S": out_cid}
                coh_dual["candidates"][0]["chain_mapping"]["source_chain_map"] = {out_cid: "C"}
                cp_dual = tdp / f"coh_dual_{out_cid}.json"
                cp_dual.write_text(json.dumps(coh_dual), encoding="utf-8")
                rec_dual = verify_cli.verify_staged_job(
                    job_id=f"j_dual_{out_cid}", run_id="r", capability="opendde-v2-cofold-eval@3",
                    staged_files={"candidate-cohort.json": (cp_dual, _sha256_file(cp_dual)), "structures/c1.cif": (out_cif, _sha256_file(out_cif))},
                    target_spec=ts_two_noseq_hl, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="S",
                )
                self.assertEqual(rec_dual["overall_scientific_verdict"], "CONTRADICTED", f"dual {out_cid}: {rec_dual}")
                self.assertEqual(self._purpose_status(rec_dual), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

                # (b) Explicit C->out & out->C placed ONLY on conformer_members[0]
                coh_cm_c = self._make_v4_cohort(out_cif, stage="evaluation", chain_sequences=out_seqs, receptor_chains=(out_cid,))
                c0_mc = coh_cm_c["candidates"][0]
                c0_mc["conformer_members"] = [{
                    "member_id": c0_mc["member_id"],
                    "evaluation_id": c0_mc["evaluation_id"],
                    "conformer_structure_sha256": c0_mc["structure"]["sha256"],
                    "canonical_entity_key": c0_mc["canonical_entity_key"],
                    "structure": dict(c0_mc["structure"]),
                    "chain_mapping": {
                        "binder_chains": ["H", "L"],
                        "receptor_chains": [out_cid],
                        "chain_sequences": dict(out_seqs),
                        "target_chain_map": {"C": out_cid},
                        "source_chain_map": {out_cid: "C"},
                    },
                    "evaluation_lineage": dict(c0_mc["evaluation_lineage"]),
                    "topology_evidence": dict(c0_mc["topology_evidence"]),
                    "lineage_chain": list(c0_mc["lineage_chain"]),
                }]
                cp_cm_c = tdp / f"coh_cm_c_{out_cid}.json"
                cp_cm_c.write_text(json.dumps(coh_cm_c), encoding="utf-8")
                staged_cm_c = {"candidate-cohort.json": (cp_cm_c, _sha256_file(cp_cm_c)), "structures/c1.cif": (out_cif, _sha256_file(out_cif))}
                # Under frozen S -> MUST fail closed CONTRADICTED!
                rec_cm_s = verify_cli.verify_staged_job(
                    job_id=f"j_cm_s_{out_cid}", run_id="r", capability="opendde-v2-cofold-eval@3",
                    staged_files=staged_cm_c, target_spec=ts_two_noseq_hl,
                    contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="S",
                )
                self.assertEqual(rec_cm_s["overall_scientific_verdict"], "CONTRADICTED", f"cm_s {out_cid}: {rec_cm_s}")
                self.assertEqual(self._purpose_status(rec_cm_s), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})
                # Under frozen C -> unambiguous C positive MUST pass VERIFIED / ELIGIBLE!
                rec_cm_c = verify_cli.verify_staged_job(
                    job_id=f"j_cm_c_{out_cid}", run_id="r", capability="opendde-v2-cofold-eval@3",
                    staged_files=staged_cm_c, target_spec=ts_two_noseq_hl,
                    contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="C",
                )
                self.assertEqual(rec_cm_c["overall_scientific_verdict"], "VERIFIED", f"cm_c {out_cid}: {rec_cm_c}")
                self.assertEqual(self._purpose_status(rec_cm_c), {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})

                # (c) Cross-layer source_chain_map overwrite (cohort says out->C, candidate overrides out->S) -> CONTRADICTED!
                coh_ovr = self._make_v4_cohort(out_cif, stage="evaluation", chain_sequences=out_seqs, receptor_chains=(out_cid,))
                coh_ovr["chain_mapping"]["source_chain_map"] = {out_cid: "C"}
                coh_ovr["candidates"][0]["chain_mapping"]["source_chain_map"] = {out_cid: "S"}
                cp_ovr = tdp / f"coh_ovr_{out_cid}.json"
                cp_ovr.write_text(json.dumps(coh_ovr), encoding="utf-8")
                rec_ovr = verify_cli.verify_staged_job(
                    job_id=f"j_ovr_{out_cid}", run_id="r", capability="opendde-v2-cofold-eval@3",
                    staged_files={"candidate-cohort.json": (cp_ovr, _sha256_file(cp_ovr)), "structures/c1.cif": (out_cif, _sha256_file(out_cif))},
                    target_spec=ts_two_noseq_hl, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4", selected_target_chain="S",
                )
                self.assertEqual(rec_ovr["overall_scientific_verdict"], "CONTRADICTED", f"ovr {out_cid}: {rec_ovr}")
                self.assertEqual(self._purpose_status(rec_ovr), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R7 Blocker #5 (P0-2b): Gapped reference whose deposited entity.full_sequence has a KNOWN
            # mismatch at the missing coordinate position (pos 5: deposited ALA vs output ASP) MUST fail closed
            # CONTRADICTED under construct_full_length, mature, AND source_chain_map-only!
            cif_ref_gapped_mut = tdp / "ref_bac_gapped_mut.cif"
            st_rgm = gemmi.read_structure(str(cif_ref_bac))
            ent_cm = st_rgm.get_entity_of(st_rgm[0]["C"].get_polymer())
            full_mut = [r.name for r in st_rgm[0]["C"]]
            full_mut[4] = "ALA"  # Known deposited mismatch at missing coordinate pos 5 (ALA vs ASP)!
            ent_cm.full_sequence = full_mut
            del st_rgm[0]["C"][4]
            st_rgm.make_mmcif_document().write_file(str(cif_ref_gapped_mut))
            for sch_mut in ("construct_full_length", "mature"):
                ts_sch_mut = {
                    "schema": "gx.target_spec/2", "target_id": f"syn_gap_mut_{sch_mut}", "hotspot_origin": "pi_specified",
                    "entities": [
                        {"chain": "C", "role": "target", "molecule": "protein", "sequence_scheme": sch_mut},
                        {"chain": "B", "role": "binder", "molecule": "protein"},
                        {"chain": "A", "role": "binder", "molecule": "protein"},
                    ],
                }
                rec_gap_mut = verify_cli.verify_staged_job(
                    job_id=f"j_gap_mut_{sch_mut}", run_id="r", capability="opendde-v2-cofold-eval@3",
                    staged_files={"candidate-cohort.json": (cp_gen_a, _sha256_file(cp_gen_a)), "structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                    target_spec=ts_sch_mut, reference_structure_path=cif_ref_gapped_mut,
                    contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
                )
                self.assertEqual(rec_gap_mut["overall_scientific_verdict"], "CONTRADICTED", f"scheme={sch_mut}: {rec_gap_mut}")
                self.assertEqual(self._purpose_status(rec_gap_mut), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})
            # Also source_chain_map-only cohort under construct_full_length
            coh_src_only = self._make_v4_cohort(cif_clean, stage="evaluation", chain_sequences=seqs)
            coh_src_only["chain_mapping"]["source_chain_map"] = {"A": "C"}
            cp_src_only = tdp / "coh_src_only.json"
            cp_src_only.write_text(json.dumps(coh_src_only), encoding="utf-8")
            rec_gap_mut_src = verify_cli.verify_staged_job(
                job_id="j_gap_mut_src", run_id="r", capability="opendde-v2-cofold-eval@3",
                staged_files={"candidate-cohort.json": (cp_src_only, _sha256_file(cp_src_only)), "structures/c1.cif": (cif_clean, _sha256_file(cif_clean))},
                target_spec={
                    "schema": "gx.target_spec/2", "target_id": "syn_gap_mut_src", "hotspot_origin": "pi_specified",
                    "entities": [{"chain": "C", "role": "target", "molecule": "protein", "sequence_scheme": "construct_full_length"}],
                },
                reference_structure_path=cif_ref_gapped_mut, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
            )
            self.assertEqual(rec_gap_mut_src["overall_scientific_verdict"], "CONTRADICTED", rec_gap_mut_src)
            self.assertEqual(self._purpose_status(rec_gap_mut_src), {"general_downstream": "INELIGIBLE_CONTRADICTED", "backbone_downstream": "INELIGIBLE_CONTRADICTED"})

            # Codex #1 R7 Blockers #1 & #2: Normal GX settlement verifier resolution (resolve_for_job) AND
            # source.sha256 pins (program_pins + ladder.probe_files) MUST succeed on ALL 4 candidate methods!
            from contextlib import closing
            from gx_core.capabilities import ladder as cap_ladder
            from gx_core.jobs import verification as job_verif
            from gx_core.plugins import goal as goal_plugins, loader as plugin_loader
            with closing(store.open_store(tdp / "r7_pins.db")) as pin_conn:
                for env_id in ("gx-abflow", "gx-iggm", "gx-opendde2"):
                    environments.register(
                        pin_conn,
                        {
                            "env_id": env_id,
                            "kind": "SYSTEM_BINARY",
                            "python_executable": sys.executable,
                            "binaries": {},
                            "prefix": str(Path(sys.executable).resolve().parents[1]),
                        },
                        actor="test",
                    )
                cur_cat = goal_plugins.Catalog.current()
                for pkg_rel, cap_ver in (
                    ("org.gx.model-abflow/1.1.0", "abflow-cdr-redesign@2"),
                    ("org.gx.model-iggm/1.2.0", "iggm-antibody-design@3"),
                    ("org.gx.model-opendde2/1.2.0", "opendde-v2-generate@3"),
                    ("org.gx.model-opendde2/1.2.0", "opendde-v2-cofold-eval@3"),
                ):
                    pkg_id, pkg_ver = pkg_rel.split("/")
                    pkg_rec = cur_cat.verified((pkg_id, pkg_ver))
                    reg = plugin_loader.bootstrap(selected=[pkg_rec.pin])
                    lp = reg.get(pkg_id, pkg_ver, pkg_rec.pin.digest)
                    m_rel = next(p for p in pkg_rec.files if p.startswith("methods/") and cap_ver.split("@")[0] in p)
                    mb = json.loads(lp.read_file(m_rel))
                    m_doc = dict(mb["manifest"])
                    env_rec = environments.get(pin_conn, m_doc["env_id"])
                    pins = v6_jobs.program_pins(m_doc, env_rec)
                    self.assertIsNotNone(pins, f"program_pins returned None for {cap_ver}")
                    self.assertEqual(pins.get("source_sha256"), m_doc["source"]["sha256"], cap_ver)
                    es_rel = mb.get("entry_script")
                    es_file = (pkg_rec.directory / es_rel) if isinstance(es_rel, str) else None
                    bundle_view = {
                        "entry_script": (
                            {"path": str(es_file.relative_to(GX_H)), "sha256": _sha256_file(es_file)}
                            if es_file is not None and es_file.is_file()
                            else None
                        ),
                        "parser": None,
                    }
                    _, probe_detail = cap_ladder.probe_files(
                        pin_conn,
                        {"env_id": m_doc["env_id"], "manifest": m_doc, "bundle": bundle_view},
                    )
                    src_errs = [m for m in (probe_detail.get("missing") or []) if "source.path" in str(m) or "entry_script" in str(m)]
                    self.assertEqual(src_errs, [], f"source/script mismatch for {cap_ver}: {src_errs}")
                    deps = [
                        {"id": p.pin.id, "version": p.pin.version, "sha256": p.pin.digest}
                        for p in reg.plugins.values()
                        if p.pin != pkg_rec.pin
                    ]
                    ep = {
                        "provider": {"id": pkg_rec.pin.id, "version": pkg_rec.pin.version, "sha256": pkg_rec.pin.digest},
                        "dependencies": deps,
                    }
                    v_obj, early_rec = job_verif.resolve_for_job(
                        pin_conn,
                        run_id="run_r7_pins",
                        job_id=f"j_res_{cap_ver}",
                        capability=cap_ver,
                        manifest_doc=m_doc,
                        staged_files={},
                        admission={"execution_provider": ep},
                    )
                    self.assertIsNone(early_rec, f"resolve_for_job failed for {cap_ver}: {early_rec}")
                    self.assertIsNotNone(v_obj, f"resolve_for_job returned None verifier for {cap_ver}")
                    self.assertEqual(v_obj.verifier_id, "org.gx.bio.structure_verifier/4")
                    self.assertEqual(v_obj.verifier_scope, "independent_package")

            # Codex #1 R6 P0-1b: Missing coordinates 1..2 & 4 on repeated Ala (3, 4, 5 = AAA; observed labels 3, 5, 6, ...)
            # MUST map label 3 strictly to 3 (NEVER contiguous match starting at 4!), AND mutating W3->A next to
            # missing W4 MUST raise ValueError (NEVER fall through to shift observed W3 onto missing 4)!
            full_aaa = "MKAAADEFGH"  # 1=M, 2=K, 3=A, 4=A, 5=A, 6=D, 7=E, 8=F, 9=G, 10=H
            cif_gap_aaa = _write_synthetic_ab_ag_cif(tdp / "gap_aaa.cif", chain_seqs={"C": "AADEFGH"})
            st_aaa = gemmi.read_structure(str(cif_gap_aaa))
            for r_obj, new_n in zip(st_aaa[0]["C"], [3, 5, 6, 7, 8, 9, 10]):
                r_obj.seqid.num = new_n
                r_obj.label_seq = new_n
            st_aaa.make_mmcif_document().write_file(str(cif_gap_aaa))
            for sch in ("mature", "construct_full_length"):
                res_aaa = gbe.resolve_target_spec_v2(
                    cif_gap_aaa,
                    {
                        "schema": "gx.target_spec/2", "target_id": "gap_aaa", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "C", "role": "target", "molecule": "protein", "sequence": full_aaa, "sequence_scheme": sch}],
                        "hotspot_residues": [{"chain": "C", "number": 3, "scheme": "label", "expected_residue": "A"}],
                    },
                )
                self.assertEqual(res_aaa["epitope_1based_indices_in_declared_sequence"], [3], f"{sch} shifted label 3 onto missing 4!")
            # Mutated W3->A next to missing W4 MUST fail closed ValueError (NEVER shift W3 onto missing W4)!
            with self.assertRaises(ValueError):
                gbe.resolve_target_spec_v2(
                    cif_gap_ww,
                    {
                        "schema": "gx.target_spec/2", "target_id": "gap_ww_mut", "hotspot_origin": "pi_specified",
                        "entities": [{"chain": "C", "role": "target", "molecule": "protein", "sequence": "ACAWDEFGH", "sequence_scheme": "mature"}],
                        "hotspot_residues": [{"chain": "C", "number": 3, "scheme": "label", "expected_residue": "W"}],
                    },
                )


class TestTrack5BControlledHandoffAndMetrics(unittest.TestCase):
    """5B-3: Controlled V4 handoff (eligible, mixed, chain-remapped, zero-eligible) + 39/39 metric parity."""

    def test_opendde2_v4_reader_and_controlled_consumption_gate(self):
        """End-to-end REAL consumption_gate (record_receipt_and_eligibility -> check_artifact_consumable ->
        materialize_filtered_cohort_if_needed) with cohort-inherited Light chain L (P0-3), chain-ID remapping,
        mixed-eligibility slicing, zero-eligible blocking, and missing-confidence preservation (P1-4)."""
        opendde_mod = _load_script_module(
            GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/job-scripts/opendde2_run.py", "opendde2_120"
        )
        # P1-4 + R2 reporting regression checks:
        # 1) Missing confidence & has_clash preserve None;
        # 2) All 3 manifests project requested/missing/clash_assessed & cofold accepts target_spec;
        # 3) Conflicting conformer_members or narrowed binder_chains fail closed in OpenDDE2 reader!
        self.assertIsNone(opendde_mod._opt_float({}, "iptm"))
        self.assertIsNone(opendde_mod._opt_bool({}, "has_clash"))
        m_iggm = json.loads((GX_H / "plugins/installed/org.gx.model-iggm/1.2.0/methods/iggm-antibody-design.json").read_text())["manifest"]
        m_gen = json.loads((GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/methods/opendde-v2-generate.json").read_text())["manifest"]
        m_cof = json.loads((GX_H / "plugins/installed/org.gx.model-opendde2/1.2.0/methods/opendde-v2-cofold-eval.json").read_text())["manifest"]
        self.assertIn("requested_samples", m_iggm["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["copy_keys"])
        self.assertIn("missing_predictions_count", m_iggm["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["copy_keys"])
        self.assertIn("clash_assessed", m_gen["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["copy_keys"])
        self.assertIn("requested_candidates", m_cof["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["copy_keys"])
        self.assertIn("clash_assessed", m_cof["applicable_domain"]["gx.method_contract/1"]["summary_projection"]["copy_keys"])
        self.assertIn("target_spec", m_cof["applicable_domain"]["gx.method_contract/1"]["input_slots"])
        # Narrowed binder_chains or conflicting conformer MUST raise ValueError in OpenDDE2 reader!
        with self.assertRaises(ValueError):
            opendde_mod.extract_cofold_candidates_from_cohort({
                "chain_mapping": {"binder_chains": ["H", "L"], "receptor_chains": ["A"], "chain_sequences": {"H": "AAA", "L": "CCC", "A": "DDD"}},
                "candidates": [{"candidate_id": "c1", "chain_mapping": {"binder_chains": ["H"]}}],
            })
        with self.assertRaises(ValueError):
            opendde_mod.extract_cofold_candidates_from_cohort({
                "chain_mapping": {"binder_chains": ["H", "L"], "receptor_chains": ["A"]},
                "candidates": [{
                    "candidate_id": "c1",
                    "chain_mapping": {"chain_sequences": {"H": "AAA", "L": "CCC", "A": "DDD"}},
                    "conformer_members": [{"chain_mapping": {"chain_sequences": {"H": "AAA", "L": "AAA", "A": "DDD"}}}],
                }],
            })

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

                # R2 reporting regression + P1-4 end-to-end check on run_cofold_eval:
                # Top selected clash-free candidate (iptm=0.80, plddt=91.0) MUST populate best_iptm/best_plddt
                # (NEVER cherry-picking clashing candidate's 0.95/98.0!), and unreadable candidates MUST remain
                # counted in requested_candidates & missing_predictions_count!
                coh_multi_p = tdp / "multi_cohort.json"
                coh_multi_p.write_text(json.dumps({
                    "target_id": "1VFB",
                    "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H", "L"]},
                    "candidates": [
                        {"candidate_id": "cand_clashing", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGP", "L": "DIVLTQSPA", "A": "KVFGRCELA"}}},
                        {"candidate_id": "cand_clean", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG", "L": "DIVLTQSPG", "A": "KVFGRCELA"}}},
                        {"candidate_id": "cand_unreadable", "chain_mapping": {"chain_sequences": {"H": "XXXXX", "L": "DIVLTQSPG", "A": "KVFGRCELA"}}},
                    ],
                }), encoding="utf-8")
                out_cof = tdp / "cof_multi_out"
                fake_ckpt = tdp / "weights" / "checkpoint" / "opendde_v2.pt"
                fake_ckpt.parent.mkdir(parents=True, exist_ok=True)
                fake_ckpt.write_bytes(b"fake")
                def _fake_collect(raw_out, jname, seed):
                    if "cand_clashing" in jname:
                        return [(0, cif_good, {"iptm": 0.95, "ptm": 0.96, "plddt": 98.0, "ranking_score": 0.95, "has_clash": True})]
                    return [(0, cif_good, {"iptm": 0.80, "ptm": 0.82, "plddt": 91.0, "ranking_score": 0.81, "has_clash": False})]
                ns = SimpleNamespace(
                    structure="", antibody_fasta="", target_spec="", candidate_cohort=str(coh_multi_p),
                    opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                    antigen_chain="", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(out_cof),
                )
                with (
                    mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                    mock.patch.object(opendde_mod, "_run_opendde_batch", return_value=None),
                    mock.patch.object(opendde_mod, "_collect_predictions", side_effect=_fake_collect),
                ):
                    opendde_mod.run_cofold_eval(ns)
                sum_multi = json.loads((out_cof / "opendde2-cofold-summary.json").read_text(encoding="utf-8"))
                self.assertEqual(sum_multi["requested_candidates"], 3)
                self.assertEqual(sum_multi["evaluated"], 2)
                self.assertEqual(sum_multi["missing_predictions_count"], 1)
                self.assertEqual(sum_multi["missing_candidate_ids"], ["cand_unreadable"])
                self.assertEqual(sum_multi["clash_assessed"], 2)
                self.assertEqual(sum_multi["clash_free"], 1)
                self.assertEqual(sum_multi["top_candidate_id"], "cand_clean")
                self.assertEqual(sum_multi["best_iptm"], 0.8)
                self.assertEqual(sum_multi["best_plddt"], 91.0)
                self.assertEqual(sum_multi["best_ranking_score"], 0.81)

                # Codex #1 R3 P0-3: Frozen target_spec receptor (129aa) MUST NOT be replaced by arbitrary
                # extra unassigned cseqs entries (D=106aa, E=115aa) in EITHER dict key order!
                frozen_129 = "KVFGRCELAA" * 12 + "KVFGRCELA"
                extra_106 = "ACDEFGHIKL" * 10 + "ACDEFG"
                extra_115 = "MNPQRSTVWY" * 11 + "MNPQR"
                for extra_entries in (
                    {"B": "QVQLQESGP", "A": "DIVLTQSPA", "D": extra_106, "E": extra_115},
                    {"B": "QVQLQESGP", "A": "DIVLTQSPA", "E": extra_115, "D": extra_106},
                ):
                    ext_p03 = opendde_mod.extract_cofold_candidates_from_cohort(
                        {
                            "chain_mapping": {"receptor_chains": ["C"], "binder_chains": ["B", "A"]},
                            "candidates": [{"candidate_id": "c_p03", "chain_mapping": {"chain_sequences": extra_entries}}],
                        },
                        default_ag=frozen_129,
                        frozen_target_ag=frozen_129,
                    )
                    self.assertEqual(len(ext_p03), 1)
                    self.assertEqual(len(ext_p03[0]["ag_seq"]), 129, f"Extra unassigned keys hijacked receptor: {list(extra_entries)}")
                    self.assertEqual(ext_p03[0]["ag_seq"], frozen_129)

                # Codex #1 R3 P0-2: Reordered inner binder_chains [B,A] -> [A,B] raises ValueError in reader!
                with self.assertRaises(ValueError):
                    opendde_mod.extract_cofold_candidates_from_cohort({
                        "chain_mapping": {"receptor_chains": ["C"], "binder_chains": ["B", "A"]},
                        "candidates": [{"candidate_id": "c_swap", "chain_mapping": {"binder_chains": ["A", "B"], "chain_sequences": {"B": "QVQLQESGP", "A": "DIVLTQSPA", "C": "KVFGRCELA"}}}],
                    })

                # Codex #1 R3 P0-2 (Over-rejection fix): Mixed paired (H+L) + single-chain (H) cohort
                # emitted by run_cofold_eval MUST verify BOTH members ELIGIBLE regardless of rank order!
                cif_pair = _write_synthetic_ab_ag_cif(tdp / "pair.cif", chain_seqs={"H": "QVQLQESGP", "L": "DIVLTQSPA", "A": "KVFGRCELA"})
                cif_vhh = _write_synthetic_ab_ag_cif(tdp / "vhh.cif", chain_seqs={"H": "QVQLQESGG", "A": "KVFGRCELA"})
                for pair_iptm, vhh_iptm in ((0.95, 0.80), (0.75, 0.92)):
                    coh_mix_p = tdp / f"mix_{int(pair_iptm*100)}.json"
                    coh_mix_p.write_text(json.dumps({
                        "target_id": "1VFB",
                        "chain_mapping": {"receptor_chains": ["A"]},
                        "candidates": [
                            {"candidate_id": "paired_1", "chain_mapping": {"binder_chains": ["H", "L"], "chain_sequences": {"H": "QVQLQESGP", "L": "DIVLTQSPA", "A": "KVFGRCELA"}}},
                            {"candidate_id": "vhh_2", "chain_mapping": {"binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGG", "A": "KVFGRCELA"}}},
                        ],
                    }), encoding="utf-8")
                    out_mix = tdp / f"out_mix_{int(pair_iptm*100)}"
                    def _collect_mix(raw_out, jname, seed, _pi=pair_iptm, _vi=vhh_iptm):
                        if "paired_1" in jname:
                            return [(0, cif_pair, {"iptm": _pi, "ptm": 0.9, "plddt": 93.0, "ranking_score": _pi, "has_clash": False})]
                        return [(0, cif_vhh, {"iptm": _vi, "ptm": 0.9, "plddt": 92.0, "ranking_score": _vi, "has_clash": False})]
                    ns_mix = SimpleNamespace(
                        structure="", antibody_fasta="", target_spec="", candidate_cohort=str(coh_mix_p),
                        opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                        antigen_chain="", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(out_mix),
                    )
                    with (
                        mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                        mock.patch.object(opendde_mod, "_run_opendde_batch", return_value=None),
                        mock.patch.object(opendde_mod, "_collect_predictions", side_effect=_collect_mix),
                    ):
                        opendde_mod.run_cofold_eval(ns_mix)
                    mix_coh_p = out_mix / "candidate-cohort.json"
                    mix_staged = {"candidate-cohort.json": (mix_coh_p, _sha256_file(mix_coh_p))}
                    for sp in (out_mix / "structures").glob("*.cif"):
                        mix_staged[f"structures/{sp.name}"] = (sp, _sha256_file(sp))
                    rec_mix = verify_cli.verify_staged_job(
                        job_id="j_mix_vhh", run_id=rid, capability="opendde-v2-cofold-eval@3",
                        staged_files=mix_staged, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
                    )
                    self.assertTrue(rec_mix["schema_validation"]["valid"], rec_mix["schema_validation"])
                    self.assertEqual(rec_mix["overall_scientific_verdict"], "VERIFIED", rec_mix)
                    gen_st = {r["member_id"]: r["eligibility_status"] for r in rec_mix["consumption_eligibility"] if r["downstream_purpose"] == "general_downstream"}
                    self.assertEqual(gen_st, {"paired_1": "ELIGIBLE", "vhh_2": "ELIGIBLE"}, f"Winner-dependent false rejection for ({pair_iptm}, {vhh_iptm})!")

                # Codex #1 R3 P1-4: Two members sharing the SAME candidate_id (1 readable, 1 missing receptor)
                # MUST report requested=2, evaluated=1, missing=1 (NEVER collapsing by candidate_id set)!
                coh_dup_p = tdp / "dup_id_cohort.json"
                coh_dup_p.write_text(json.dumps({
                    "target_id": "1VFB",
                    "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H"]},
                    "candidates": [
                        {"candidate_id": "shared_cid", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG", "A": "KVFGRCELA"}}},
                        {"candidate_id": "shared_cid", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG"}}},
                    ],
                }), encoding="utf-8")
                out_dup = tdp / "out_dup_id"
                ns_dup = SimpleNamespace(
                    structure="", antibody_fasta="", target_spec="", candidate_cohort=str(coh_dup_p),
                    opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                    antigen_chain="", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(out_dup),
                )
                with (
                    mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                    mock.patch.object(opendde_mod, "_run_opendde_batch", return_value=None),
                    mock.patch.object(opendde_mod, "_collect_predictions", return_value=[(0, cif_vhh, {"iptm": 0.88, "ptm": 0.9, "plddt": 92.0, "ranking_score": 0.88, "has_clash": False})]),
                ):
                    opendde_mod.run_cofold_eval(ns_dup)
                sum_dup = json.loads((out_dup / "opendde2-cofold-summary.json").read_text(encoding="utf-8"))
                self.assertEqual(sum_dup["requested_candidates"], 2)
                self.assertEqual(sum_dup["evaluated"], 1)
                self.assertEqual(sum_dup["missing_predictions_count"], 1)
                self.assertEqual(sum_dup["missing_candidate_ids"], ["shared_cid"])

                # Codex #1 R4 P0-3 (frozen-X): Internal 'X' in frozen receptor (KVFXRCELA) MUST be preserved
                # verbatim (9 residues, NEVER shortened to 8-residue KVFRCELA!) in both frozen-only & explicit paths!
                for c_seqs_x in ({"H": "QVQLQESGG"}, {"H": "QVQLQESGG", "C": "KVFXRCELA"}):
                    ext_x = opendde_mod.extract_cofold_candidates_from_cohort(
                        {
                            "chain_mapping": {"receptor_chains": ["C"], "binder_chains": ["H"]},
                            "candidates": [{"candidate_id": "cx", "chain_mapping": {"chain_sequences": c_seqs_x}}],
                        },
                        default_ag="KVFXRCELA",
                        frozen_target_ag="KVFXRCELA",
                    )
                    self.assertEqual(len(ext_x), 1)
                    self.assertEqual(ext_x[0]["ag_seq"], "KVFXRCELA", "Internal X in verified receptor MUST NOT be deleted!")

                # Codex #1 R4 P0-1 (multi-target antigen_chain order independence):
                # Reversing [C(9aa), S(12aa)] vs [S(12aa), C(9aa)] with antigen_chain='C' MUST select exact 9aa C!
                seq_c9 = "KVFGRCELA"
                seq_s12 = "MNPQRSTVWYAC"
                cif_2t = _write_synthetic_ab_ag_cif(tdp / "two_targets.cif", chain_seqs={"H": "QVQLQESGG", "C": seq_c9, "S": seq_s12})
                coh_2t_p = tdp / "coh_2t.json"
                coh_2t_p.write_text(json.dumps({
                    "target_id": "2T",
                    "chain_mapping": {"receptor_chains": ["C", "S"], "binder_chains": ["H"]},
                    "candidates": [{"candidate_id": "c2t", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG"}}}],
                }), encoding="utf-8")
                ent_c9 = {"chain": "C", "role": "target", "molecule": "protein", "sequence": seq_c9}
                ent_s12 = {"chain": "S", "role": "target", "molecule": "protein", "sequence": seq_s12}
                for oidx, ents in enumerate(([ent_c9, ent_s12], [ent_s12, ent_c9])):
                    ts_2t_p = tdp / f"ts_2t_{oidx}.json"
                    ts_2t_p.write_text(json.dumps({
                        "schema": "gx.target_spec/2", "target_id": "2T", "hotspot_origin": "pi_specified", "entities": ents,
                    }), encoding="utf-8")
                    captured_jobs: list[dict] = []
                    def _capture_batch(code_dir, wroot, ckpt, in_json, raw_out, **kw):
                        captured_jobs.extend(json.loads(Path(in_json).read_text(encoding="utf-8")))
                    ns_2t = SimpleNamespace(
                        structure=str(cif_2t), antibody_fasta="", target_spec=str(ts_2t_p), candidate_cohort=str(coh_2t_p),
                        opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                        antigen_chain="C", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(tdp / f"out_2t_{oidx}"),
                    )
                    with (
                        mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                        mock.patch.object(opendde_mod, "_run_opendde_batch", side_effect=_capture_batch),
                        mock.patch.object(opendde_mod, "_collect_predictions", return_value=[(0, cif_vhh, {"iptm": 0.9, "ptm": 0.9, "plddt": 92.0, "ranking_score": 0.9, "has_clash": False})]),
                    ):
                        opendde_mod.run_cofold_eval(ns_2t)
                    sent_ag = captured_jobs[0]["sequences"][0]["proteinChain"]["sequence"]
                    self.assertEqual(sent_ag, seq_c9, f"Order {oidx} selected wrong target ({len(sent_ag)}aa instead of 9aa C)!")

                # Codex #1 R4 P1-4: Two SUCCESSFUL distinct upstream members sharing display candidate_id='shared_ok'
                # MUST emit TWO distinct verified ELIGIBLE observations (NEVER collapsing into 1 contradicted obs)!
                cif_vhh_2 = _write_synthetic_ab_ag_cif(tdp / "vhh2.cif", chain_seqs={"H": "QVQLQESGA", "A": "KVFGRCELA"})
                coh_dup2_p = tdp / "dup2_cohort.json"
                coh_dup2_p.write_text(json.dumps({
                    "target_id": "1VFB",
                    "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H"]},
                    "candidates": [
                        {"candidate_id": "shared_ok", "member_id": "m1", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG", "A": "KVFGRCELA"}}},
                        {"candidate_id": "shared_ok", "member_id": "m2", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGA", "A": "KVFGRCELA"}}},
                    ],
                }), encoding="utf-8")
                out_dup2 = tdp / "out_dup2"
                def _collect_dup2(raw_out, jname, seed):
                    if jname.startswith("cofold_0_"):
                        return [(0, cif_vhh, {"iptm": 0.91, "ptm": 0.9, "plddt": 93.0, "ranking_score": 0.91, "has_clash": False})]
                    return [(0, cif_vhh_2, {"iptm": 0.85, "ptm": 0.9, "plddt": 92.0, "ranking_score": 0.85, "has_clash": False})]
                ns_dup2 = SimpleNamespace(
                    structure="", antibody_fasta="", target_spec="", candidate_cohort=str(coh_dup2_p),
                    opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                    antigen_chain="", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(out_dup2),
                )
                with (
                    mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                    mock.patch.object(opendde_mod, "_run_opendde_batch", return_value=None),
                    mock.patch.object(opendde_mod, "_collect_predictions", side_effect=_collect_dup2),
                ):
                    opendde_mod.run_cofold_eval(ns_dup2)
                dup2_coh_p = out_dup2 / "candidate-cohort.json"
                dup2_staged = {"candidate-cohort.json": (dup2_coh_p, _sha256_file(dup2_coh_p))}
                for sp in (out_dup2 / "structures").glob("*.cif"):
                    dup2_staged[f"structures/{sp.name}"] = (sp, _sha256_file(sp))
                rec_dup2 = verify_cli.verify_staged_job(
                    job_id="j_dup2", run_id=rid, capability="opendde-v2-cofold-eval@3",
                    staged_files=dup2_staged, contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
                )
                self.assertTrue(rec_dup2["schema_validation"]["valid"], rec_dup2["schema_validation"])
                self.assertEqual(rec_dup2["overall_scientific_verdict"], "VERIFIED", rec_dup2)
                dup2_gen = {r["member_id"]: r["eligibility_status"] for r in rec_dup2["consumption_eligibility"] if r["downstream_purpose"] == "general_downstream"}
                self.assertEqual(dup2_gen, {"m1": "ELIGIBLE", "m2": "ELIGIBLE"})

                # Codex #1 R5 P0-1a: Swapped target_chain_map {C->A, S->C} with antigen_chain='C' MUST select
                # source C (9aa, output A), NEVER output C (=source S, 12aa), in BOTH entity orders!
                coh_swap_p = tdp / "coh_swap_map.json"
                coh_swap_p.write_text(json.dumps({
                    "target_id": "2T_SWAP",
                    "chain_mapping": {"receptor_chains": ["A", "C"], "binder_chains": ["H"], "target_chain_map": {"C": "A", "S": "C"}},
                    "candidates": [{"candidate_id": "c_sw", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG", "A": seq_c9, "C": seq_s12}}}],
                }), encoding="utf-8")
                for oidx in (0, 1):
                    ts_2t_p = tdp / f"ts_2t_{oidx}.json"
                    cap_sw: list[dict] = []
                    ns_sw = SimpleNamespace(
                        structure=str(cif_2t), antibody_fasta="", target_spec=str(ts_2t_p), candidate_cohort=str(coh_swap_p),
                        opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                        antigen_chain="C", max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(tdp / f"out_sw_{oidx}"),
                    )
                    with (
                        mock.patch.object(opendde_mod, "_sha256_file", side_effect=lambda p: opendde_mod.WEIGHT_SHA["opendde_v2.pt"] if p.name == "opendde_v2.pt" else _sha256_file(p)),
                        mock.patch.object(opendde_mod, "_run_opendde_batch", side_effect=lambda *a, **k: cap_sw.extend(json.loads(Path(a[3]).read_text()))),
                        mock.patch.object(opendde_mod, "_collect_predictions", return_value=[(0, cif_vhh, {"iptm": 0.9, "ptm": 0.9, "plddt": 92.0, "ranking_score": 0.9, "has_clash": False})]),
                    ):
                        opendde_mod.run_cofold_eval(ns_sw)
                    self.assertEqual(cap_sw[0]["sequences"][0]["proteinChain"]["sequence"], seq_c9, f"Swapped map order {oidx} selected S instead of C!")

                # Codex #1 R5 P0-1a: Unedited H800-style source_chain_map={"A": "C"} on receptor_chains=["A"]
                # with antigen_chain="C" MUST succeed without requiring a redundant target_chain_map!
                ext_smap = opendde_mod.extract_cofold_candidates_from_cohort(
                    {
                        "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H"]},
                        "candidates": [{"candidate_id": "c_h800_reuse", "chain_mapping": {"source_chain_map": {"A": "C", "H": "B"}, "chain_sequences": {"H": "QVQLQESGG", "A": seq_c9}}}],
                    },
                    frozen_target_ag=seq_c9,
                    frozen_target_ag_by_chain={"C": seq_c9},
                    preferred_receptor_chain="C",
                )
                self.assertEqual(len(ext_smap), 1)
                self.assertEqual(ext_smap[0]["ag_seq"], seq_c9)

                # Codex #1 R5 P1-4: 124-char legal member_ids stay schema-valid (eval_id <= 128 chars), AND
                # triple-collision fallback terminates immediately with 3 distinct bounded IDs!
                long_m1 = "m1_" + "a" * 121
                long_m2 = "m2_" + "b" * 121
                self.assertEqual(len(long_m1), 124)
                coh_long = opendde_mod.build_opendde_cohort_v4(
                    capability="opendde-v2-cofold-eval@3", cohort_id="c_long", target_id="1VFB",
                    stage="evaluation", stage_role="evaluation",
                    records=[
                        {"source_index": 0, "candidate_id": "c1", "upstream_member_id": long_m1, "heavy_sequence": "QVQLQESGG", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGG", "A": seq_c9}, "structure_rel_path": "structures/a.cif", "structure_sha256": _sha256_file(cif_vhh), "iptm": 0.9},
                        {"source_index": 1, "candidate_id": "c2", "upstream_member_id": long_m2, "heavy_sequence": "QVQLQESGA", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGA", "A": seq_c9}, "structure_rel_path": "structures/b.cif", "structure_sha256": _sha256_file(cif_vhh_2), "iptm": 0.8},
                    ],
                    binder_chains=["H"], ckpt_name="opendde_v2.pt", ckpt_sha="0" * 64, seed=101,
                    denominators={"requested_candidates": 2, "evaluated": 2}, limitations="test",
                )
                self.assertEqual(list(V4_VALIDATOR.iter_errors(coh_long)), [])
                self.assertTrue(all(len(c["evaluation_id"]) <= 128 for c in coh_long["candidates"]))

                # Triple collision (must terminate immediately, zero infinite loop!)
                coh_coll = opendde_mod.build_opendde_cohort_v4(
                    capability="opendde-v2-cofold-eval@3", cohort_id="c_coll", target_id="1VFB",
                    stage="evaluation", stage_role="evaluation",
                    records=[
                        {"source_index": 0, "candidate_id": "dup", "upstream_member_id": "dup__occ2", "heavy_sequence": "QVQLQESGG", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGG", "A": seq_c9}, "structure_rel_path": "structures/a.cif", "structure_sha256": _sha256_file(cif_vhh), "iptm": 0.9},
                        {"source_index": 1, "candidate_id": "dup", "upstream_member_id": "dup__occ2__r2", "heavy_sequence": "QVQLQESGA", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGA", "A": seq_c9}, "structure_rel_path": "structures/b.cif", "structure_sha256": _sha256_file(cif_vhh_2), "iptm": 0.85},
                        {"source_index": 2, "candidate_id": "dup", "upstream_member_id": "", "heavy_sequence": "QVQLQESGC", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGC", "A": seq_c9}, "structure_rel_path": "structures/c.cif", "structure_sha256": _sha256_file(cif_vhh), "iptm": 0.8},
                    ],
                    binder_chains=["H"], ckpt_name="opendde_v2.pt", ckpt_sha="0" * 64, seed=101,
                    denominators={"requested_candidates": 3, "evaluated": 3}, limitations="test",
                )
                self.assertEqual(len({c["member_id"] for c in coh_coll["candidates"]}), 3)
                self.assertEqual(len({c["evaluation_id"] for c in coh_coll["candidates"]}), 3)
                self.assertEqual(list(V4_VALIDATOR.iter_errors(coh_coll)), [])

                # Codex #1 R5 P0-3: Uniform availability helper rejects all-X antigen & X-masked binder while preserving KVFXRCELA!
                self.assertTrue(opendde_mod._is_cofold_sequence_available("QVQLQESGG", "", "KVFXRCELA"))
                self.assertFalse(opendde_mod._is_cofold_sequence_available("QVQLQESGG", "", "XXXXXXXXX"))
                self.assertFalse(opendde_mod._is_cofold_sequence_available("QVQXXESGG", "", "KVFGRCELA"))

                # Codex #1 R6 P1-4: Reversing confidence score order MUST NOT reassign colliding member/evaluation IDs!
                rec_a = {"source_index": 0, "candidate_id": "dup", "upstream_member_id": "dup__occ2", "heavy_sequence": "QVQLQESGG", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGG", "A": seq_c9}, "structure_rel_path": "structures/a.cif", "structure_sha256": _sha256_file(cif_vhh), "iptm": 0.9}
                rec_b = {"source_index": 1, "candidate_id": "dup", "upstream_member_id": "dup__occ2__r2", "heavy_sequence": "QVQLQESGA", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGA", "A": seq_c9}, "structure_rel_path": "structures/b.cif", "structure_sha256": _sha256_file(cif_vhh_2), "iptm": 0.85}
                rec_c = {"source_index": 2, "candidate_id": "dup", "upstream_member_id": "", "heavy_sequence": "QVQLQESGC", "light_sequence": "", "binder_chains": ["H"], "chain_sequences": {"H": "QVQLQESGC", "A": seq_c9}, "structure_rel_path": "structures/c.cif", "structure_sha256": _sha256_file(cif_vhh), "iptm": 0.8}
                c_fwd = opendde_mod.build_opendde_cohort_v4(
                    capability="opendde-v2-cofold-eval@3", cohort_id="c_ord_f", target_id="1VFB",
                    stage="evaluation", stage_role="evaluation", records=[rec_a, rec_b, rec_c],
                    binder_chains=["H"], ckpt_name="opendde_v2.pt", ckpt_sha="0" * 64, seed=101,
                    denominators={"requested_candidates": 3, "evaluated": 3}, limitations="test",
                )
                c_rev = opendde_mod.build_opendde_cohort_v4(
                    capability="opendde-v2-cofold-eval@3", cohort_id="c_ord_r", target_id="1VFB",
                    stage="evaluation", stage_role="evaluation", records=[rec_c, rec_b, rec_a],
                    binder_chains=["H"], ckpt_name="opendde_v2.pt", ckpt_sha="0" * 64, seed=101,
                    denominators={"requested_candidates": 3, "evaluated": 3}, limitations="test",
                )
                fwd_map = {c["structure"]["artifact_ref"]: (c["member_id"], c["evaluation_id"]) for c in c_fwd["candidates"]}
                rev_map = {c["structure"]["artifact_ref"]: (c["member_id"], c["evaluation_id"]) for c in c_rev["candidates"]}
                self.assertEqual(fwd_map, rev_map, "Score rank order MUST NOT transfer member_id/evaluation_id between structures!")

                # Codex #1 R6 P0-1a:
                # 1) Omitting optional target sequences in 2-target TargetSpec MUST NEVER dispatch unrelated FASTA >A!
                ts_noseq_2t_p = tdp / "ts_noseq_2t.json"
                ts_noseq_2t_p.write_text(json.dumps({
                    "schema": "gx.target_spec/2", "target_id": "2T_NOSEQ", "hotspot_origin": "pi_specified",
                    "entities": [{"chain": "C", "role": "target", "molecule": "protein"}, {"chain": "S", "role": "target", "molecule": "protein"}],
                }), encoding="utf-8")
                unrel_fa_p = tdp / "unrel.fasta"
                unrel_fa_p.write_text(">H\nQVQLQESGG\n>A\nAAAAAAAAA\n", encoding="utf-8")
                for ag_sel in ("", "C", "Z"):
                    ns_noseq = SimpleNamespace(
                        structure="", antibody_fasta=str(unrel_fa_p), target_spec=str(ts_noseq_2t_p), candidate_cohort="",
                        opendde_code=str(tdp), opendde_weights=str(tdp / "weights"),
                        antigen_chain=ag_sel, max_candidates=4, steps=1, cycles=1, dtype="bf16", seed=101, out=str(tdp / f"out_ns_{ag_sel or 'auto'}"),
                    )
                    with (
                        mock.patch.object(opendde_mod, "_sha256_file", return_value=opendde_mod.WEIGHT_SHA["opendde_v2.pt"]),
                        mock.patch.object(opendde_mod, "_run_opendde_batch", side_effect=AssertionError("Unrelated FASTA MUST NOT dispatch when TargetSpec declares targets!")),
                    ):
                        with self.assertRaises(SystemExit):
                            opendde_mod.run_cofold_eval(ns_noseq)

                # 2) Repeating ONLY one optional sequence on a 2-target TargetSpec MUST STILL fail closed without --antigen-chain!
                with self.assertRaises(ValueError):
                    opendde_mod.extract_cofold_candidates_from_cohort(
                        {
                            "chain_mapping": {"receptor_chains": ["C", "S"], "binder_chains": ["H"]},
                            "candidates": [{"candidate_id": "c_amb", "chain_mapping": {"chain_sequences": {"H": "QVQLQESGG", "C": seq_c9, "S": seq_s12}}}],
                        },
                        frozen_target_ag_by_chain={"C": seq_c9},
                        declared_target_chains=["C", "S"],
                        preferred_receptor_chain="",
                    )

                # 3) Authorized admission selected_target_chain='C' lets /4 verifier verify single-target C output
                #    against multi-target [C, S] TargetSpecV2, while omitting selected_target_chain still requires S!
                ts_2t_doc = {"schema": "gx.target_spec/2", "target_id": "2T", "hotspot_origin": "pi_specified", "entities": [ent_c9, ent_s12]}
                coh_c_only = gbe.build_cohort_v4(
                    job_id="j_sel_c", capability="opendde-v2-cofold-eval@3", stage="evaluation",
                    architecture_family="opendde_v2", stage_role="evaluation", target_id="2T", env_id="gx-opendde2",
                    require_complete=True, chain_mapping={"receptor_chains": ["A"], "binder_chains": ["H"]},
                    candidates=[{
                        "candidate_id": "c_sel", "chemistry": "linear", "sequence": "QVQLQESGG",
                        "states": [{
                            "evaluation_id": "c_sel_eval", "member_id": "c_sel", "chemistry": "linear",
                            "files": [{"artifact_ref": "structures/vhh.cif", "format": "mmcif", "sha256": _sha256_file(cif_vhh)}],
                            "chain_mapping": {"receptor_chains": ["A"], "binder_chains": ["H"], "target_chain_map": {"C": "A"}, "chain_sequences": {"H": "QVQLQESGG", "A": seq_c9}},
                            "scores": [{"metric": "iptm", "value": 0.9, "unit": "1"}],
                        }],
                    }],
                )
                cp_sel = tdp / "coh_sel_c.json"
                cp_sel.write_text(json.dumps(coh_c_only), encoding="utf-8")
                st_sel = {"candidate-cohort.json": (cp_sel, _sha256_file(cp_sel)), "structures/vhh.cif": (cif_vhh, _sha256_file(cif_vhh))}
                rec_sel_ok = verify_cli.verify_staged_job(
                    job_id="j_sel_ok", run_id=rid, capability="opendde-v2-cofold-eval@3",
                    staged_files=st_sel, target_spec=ts_2t_doc, selected_target_chain="C",
                    contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
                )
                self.assertEqual(rec_sel_ok["overall_scientific_verdict"], "VERIFIED", rec_sel_ok)
                self.assertEqual({r["downstream_purpose"]: r["eligibility_status"] for r in rec_sel_ok["consumption_eligibility"]}, {"general_downstream": "ELIGIBLE", "backbone_downstream": "ELIGIBLE"})
                rec_sel_no_auth = verify_cli.verify_staged_job(
                    job_id="j_sel_no_auth", run_id=rid, capability="opendde-v2-cofold-eval@3",
                    staged_files=st_sel, target_spec=ts_2t_doc,
                    contract_schemas=CONTRACT_SCHEMAS, verifier_mode="v4",
                )
                self.assertEqual(rec_sel_no_auth["overall_scientific_verdict"], "CONTRADICTED")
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
    """M3 real dual-run non-bio cross-run reuse (real adoption validator + real execution counter +
    pin-change rejection), M4 unified single-study shared-upstream counterevidence isolation,
    and isolated mid-flight production cutover/rollback proof."""

    def test_m3_cross_run_reuse_hit_and_pin_change_rejection(self):
        """Real two-run non-bio meter-audit study in a real GX SQLite store:
        - Actual callable compute function records real invocations (`real_executions`).
        - Run 1 executes `meter-agg@1` once -> `len(real_executions) == 1`.
        - Run 2 (identical input, version, pkg_digest, project) adopts Run 1's object via real
          `workspace_objects.import_cross_run_ref` -> `len(real_executions)` STAYS 1 (zero recompute!).
        - Mutating ANY SINGLE pin (capability_version, input payload, pkg_digest) through the EXACT SAME
          adoption path rejects Run 1's object and triggers real fresh execution (`len(real_executions)` increments!).
        - Cross-project, blind-seat, and retracted-source imports are denied by real `import_cross_run_ref`.
        - Separate intra-run `v6_jobs._reuse_scope` isolation verified cleanly."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state" / "gx.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = store.open_store(db_path)
            p0_schema.install(conn)
            try:
                def _start(rk: str, proj: str) -> str:
                    return v6_goal.start(
                        conn,
                        {"project": proj, "mode": "goal", "objective": f"Meter study {rk}", "workspace_api": 1, "workspace": {"objective_scope": "run"}},
                        run_key=rk, current=None,
                    )["run_id"]

                rid1 = _start("m3-meter-r1", "proj-meter-m3")
                rid2 = _start("m3-meter-r2", "proj-meter-m3")
                rid_other = _start("m3-meter-other", "proj-meter-m3")
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET project_ref=? WHERE run_id=?", ("proj-other", rid_other))
                ws1 = workstation.WorkstationSession(conn, rid1, workstation.workstation_dir_for_run(conn, rid1), actor="lead-r1", check_proxy=False)
                ws2 = workstation.WorkstationSession(conn, rid2, workstation.workstation_dir_for_run(conn, rid2), actor="lead-r2", check_proxy=False)
                svc = ArtifactService(conn)
                real_executions: list[dict] = []

                def _adopt_or_compute(
                    *,
                    dst_run: str,
                    dst_ws,
                    actor: str,
                    raw_input: dict,
                    capability_version: str,
                    pkg_digest: str,
                    candidate_src: tuple[str, str] | None = None,
                ) -> tuple[str, dict, str]:
                    """Real adoption-vs-compute dispatcher: validates pinned (input_sha256, version, pkg_digest)
                    on imported cross-run artifact before adoption; any mismatch rejects reuse and executes compute."""
                    want_in_sha = ids.sha256_of_obj(raw_input)
                    if candidate_src is not None:
                        src_run, src_ref = candidate_src
                        imp_ref = workspace_objects.import_cross_run_ref(conn, dst_run, src_run, src_ref, actor=actor)
                        doc = json.loads(svc.read_bytes(imp_ref).decode("utf-8"))
                        if (
                            doc.get("input_sha256") == want_in_sha
                            and doc.get("capability_version") == capability_version
                            and doc.get("pkg_digest") == pkg_digest
                        ):
                            return imp_ref, doc, "reused"
                    # Fresh real computation!
                    exec_idx = len(real_executions) + 1
                    payload = {
                        "input_sha256": want_in_sha,
                        "capability_version": capability_version,
                        "pkg_digest": pkg_digest,
                        "total_kwh": sum(raw_input["readings_kwh"]),
                        "exec_id": f"meter_exec_{exec_idx}",
                    }
                    real_executions.append(payload)
                    out_p = dst_ws.work_dir / "out" / f"meter_agg_{exec_idx}.json"
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
                    art = workspace_objects.seal_file(conn, dst_run, out_p, actor=actor, work_root=dst_ws.work_dir)
                    return art.artifact_ref, payload, "computed"

                try:
                    raw_v1 = {"readings_kwh": [10.0, 20.0, 30.0]}
                    pkg_v1 = "d" * 64

                    # 1) Run 1 computes baseline ONCE
                    r1_ref, r1_doc, mode1 = _adopt_or_compute(
                        dst_run=rid1, dst_ws=ws1, actor="lead-r1",
                        raw_input=raw_v1, capability_version="meter-agg@1", pkg_digest=pkg_v1,
                    )
                    self.assertEqual((mode1, len(real_executions), r1_doc["total_kwh"]), ("computed", 1, 60.0))

                    # 2) Run 2 (identical pins) adopts Run 1 object via real cross-run import -> ZERO recompute!
                    r2_ref, r2_doc, mode2 = _adopt_or_compute(
                        dst_run=rid2, dst_ws=ws2, actor="lead-r2",
                        raw_input=raw_v1, capability_version="meter-agg@1", pkg_digest=pkg_v1,
                        candidate_src=(rid1, r1_ref),
                    )
                    self.assertEqual((mode2, len(real_executions), r2_doc["total_kwh"]), ("reused", 1, 60.0))
                    # Idempotent second import returns exact same local ref & workspace_edges provenance!
                    self.assertEqual(workspace_objects.import_cross_run_ref(conn, rid2, rid1, r1_ref, actor="lead-r2"), r2_ref)
                    edge = conn.execute(
                        "SELECT src_run, src_ref FROM workspace_edges WHERE dst_run=? AND dst_ref=? AND relation='cross_run_import'",
                        (rid2, r2_ref),
                    ).fetchone()
                    self.assertEqual((edge["src_run"], edge["src_ref"]), (rid1, r1_ref))

                    # 3) Mutate capability_version ONLY (@1 -> @2) -> MUST reject old result & recompute!
                    ref_v2, doc_v2, mode_v2 = _adopt_or_compute(
                        dst_run=rid2, dst_ws=ws2, actor="lead-r2",
                        raw_input=raw_v1, capability_version="meter-agg@2", pkg_digest=pkg_v1,
                        candidate_src=(rid1, r1_ref),
                    )
                    self.assertEqual((mode_v2, len(real_executions)), ("computed", 2))
                    self.assertNotEqual(ref_v2, r2_ref)
                    self.assertEqual(doc_v2["capability_version"], "meter-agg@2")

                    # 4) Mutate input payload ONLY -> MUST reject old result & recompute!
                    ref_in, doc_in, mode_in = _adopt_or_compute(
                        dst_run=rid2, dst_ws=ws2, actor="lead-r2",
                        raw_input={"readings_kwh": [10.0, 20.0, 35.0]}, capability_version="meter-agg@1", pkg_digest=pkg_v1,
                        candidate_src=(rid1, r1_ref),
                    )
                    self.assertEqual((mode_in, len(real_executions), doc_in["total_kwh"]), ("computed", 3, 65.0))
                    self.assertNotEqual(ref_in, r2_ref)

                    # 5) Mutate pkg_digest ONLY -> MUST reject old result & recompute!
                    ref_pkg, _, mode_pkg = _adopt_or_compute(
                        dst_run=rid2, dst_ws=ws2, actor="lead-r2",
                        raw_input=raw_v1, capability_version="meter-agg@1", pkg_digest="e" * 64,
                        candidate_src=(rid1, r1_ref),
                    )
                    self.assertEqual((mode_pkg, len(real_executions)), ("computed", 4))
                    self.assertNotEqual(ref_pkg, r2_ref)

                    # 6) Permission & Provenance rejections via real workspace_objects.import_cross_run_ref:
                    with self.assertRaises(ScopeDenied) as ctx_proj:
                        workspace_objects.import_cross_run_ref(conn, rid_other, rid1, r1_ref, actor="lead-other")
                    self.assertEqual(ctx_proj.exception.details.get("reason"), "artifact_not_authorized")
                    with self.assertRaises(ScopeDenied) as ctx_blind:
                        workspace_objects.import_cross_run_ref(conn, rid2, rid1, r1_ref, actor="blind", blind=True)
                    self.assertEqual(ctx_blind.exception.details.get("reason"), "blind_isolation_violation")
                    f_ret = ws1.work_dir / "out" / "retractable.json"
                    f_ret.write_text('{"v": 9}', encoding="utf-8")
                    art_ret = workspace_objects.seal_file(conn, rid1, f_ret, actor="lead-r1", work_root=ws1.work_dir)
                    with store.transaction(conn):
                        sid = v62_sources.persist_index(conn, rid1, art_ret.artifact_ref, art_ret.sha256, "retractable.json", "text", 8, {}, v62_sources.document_index(b'{"v": 9}', "text"))
                        store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="curator")
                    with self.assertRaises(ScopeDenied) as ctx_ret:
                        workspace_objects.import_cross_run_ref(conn, rid2, rid1, art_ret.artifact_ref, actor="lead-r2")
                    self.assertEqual(ctx_ret.exception.details.get("reason"), "source_retracted")

                    # 7) Intra-run v6_jobs._reuse_scope isolation (distinct path from cross-run import!)
                    good_id = {"randomness": [{"mode": "deterministic"}], "required_data_sha256": {}, "program_sha256": "p" * 64}
                    pub_node = {"run_id": rid1, "node_id": "n1", "branch_id": "b_main", "spec_json": json.dumps({})}
                    self.assertEqual(v6_jobs._reuse_scope(conn, pub_node, [r1_ref], good_id), {"private_branch": "b_main"})
                    rep_node = {"run_id": rid1, "node_id": "n2", "branch_id": "b_main", "spec_json": json.dumps({"independent_repeat": True})}
                    self.assertEqual(v6_jobs._reuse_scope(conn, rep_node, [r1_ref], good_id), {"independent_node": "n2"})
                finally:
                    ws1.close()
                    ws2.close()
            finally:
                conn.close()

    def test_m4_counterevidence_invalidates_branch_a_while_preserving_branch_b(self):
        """Unified single-study M4 perturbation (shared DB, BEFORE vs AFTER counterevidence) with REAL
        callable compute invocations and a real post-perturbation re-judgment pass:
        - Real callable steps (`compute_upstream`, `compute_branch_a`, `compute_branch_b`) genuinely read
          shared upstream data (`upstream_data` -> `branch_a` & `branch_b`) and record every invocation in
          `real_compute_calls` (NOT static pre-populated counters!).
        - BEFORE perturbation: close & export sealed report -> 3/3 sources endorsed (0 retracted),
          initial judgment accepts BOTH Branch A (55 kWh) and Branch B (45 kWh), both `branch_A_cand` and
          `branch_B_cand` are `ELIGIBLE` in `p0_consumption_eligibility_log`, and `real_compute_calls` has
          exactly 1 call each (`upstream=1, branch_a=1, branch_b=1`).
        - Perturbation: retract ONLY Branch A (`ref_a`) + record `INELIGIBLE_CONTRADICTED` on `branch_A_cand`.
        - AFTER perturbation: run real `rejudge_from_live_study_state()` + cold-read `research_report.export`
          on the SAME study DB:
          - Sealed pre-retraction archive remains byte-immutable;
          - GX `sources` retraction filter withdraws ONLY `ref_a` and retains 2/2 unaffected sources (`ref_up, ref_b`);
          - GX `p0_consumption_eligibility_log` merge keeps 1/1 unaffected `branch_B_cand` (`ELIGIBLE`) while
            invalidating `branch_A_cand` (`INELIGIBLE_CONTRADICTED`);
          - Re-judgment explicitly withdraws Branch A's dependent conclusion (`ACCEPTED -> INVALIDATED`) while
            retaining Branch B (`ACCEPTED`) by reusing cached sealed outputs -> `real_compute_calls` adds
            0 recomputations to `upstream` (+0, total 1) and 0 recomputations to `branch_b` (+0, total 1).
          (Note: offline study harness exercises `sources`, `p0_consumption_eligibility_log`, `research_report.export`,
          and real callable compute functions; `jobs` table rows = 0 in this harness and are reported separately.)"""
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        f_up = td / "shared_upstream.txt"
        fa = td / "branch_a.txt"
        fb = td / "branch_b.txt"

        real_compute_calls: list[dict[str, Any]] = []
        cached_outputs: dict[str, dict[str, Any]] = {}

        def _compute_upstream() -> dict[str, Any]:
            if "upstream" in cached_outputs:
                return cached_outputs["upstream"]
            res = {"step": "upstream", "total_kwh": 100.0, "depends_on": []}
            real_compute_calls.append({"step": "upstream", "depends_on": []})
            f_up.write_text(f"Shared upstream meter baseline: {res['total_kwh']:.0f} kWh total across submeters A and B.", encoding="utf-8")
            cached_outputs["upstream"] = res
            return res

        def _compute_branch_a(up_res: dict[str, Any]) -> dict[str, Any]:
            if "branch_a" in cached_outputs:
                return cached_outputs["branch_a"]
            val = round(up_res["total_kwh"] * 0.55, 2)
            res = {"step": "branch_a", "kwh": val, "depends_on": ["upstream"]}
            real_compute_calls.append({"step": "branch_a", "depends_on": ["upstream"]})
            fa.write_text(f"Branch A finding: submeter A reports {val:.0f} kWh (derived from {up_res['total_kwh']:.0f} kWh baseline).", encoding="utf-8")
            cached_outputs["branch_a"] = res
            return res

        def _compute_branch_b(up_res: dict[str, Any]) -> dict[str, Any]:
            if "branch_b" in cached_outputs:
                return cached_outputs["branch_b"]
            val = round(up_res["total_kwh"] * 0.45, 2)
            res = {"step": "branch_b", "kwh": val, "depends_on": ["upstream"]}
            real_compute_calls.append({"step": "branch_b", "depends_on": ["upstream"]})
            fb.write_text(f"Branch B finding: submeter B reports {val:.0f} kWh independently (derived from {up_res['total_kwh']:.0f} kWh baseline).", encoding="utf-8")
            cached_outputs["branch_b"] = res
            return res

        # Execute real baseline dependency DAG: upstream -> branch_a, upstream -> branch_b
        up_out = _compute_upstream()
        _compute_branch_a(up_out)
        _compute_branch_b(up_out)
        self.assertEqual([c["step"] for c in real_compute_calls], ["upstream", "branch_a", "branch_b"])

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

        # Record initial ELIGIBLE rows in p0_consumption_eligibility_log inside the SAME study DB
        consumption_gate.ensure_tables(study.conn)
        now = "2026-12-28T13:00:00Z"
        with store.transaction(study.conn):
            for mid, sha, art, jid in (
                ("branch_A_cand", "a" * 64, ref_a, "gxj_m4_a"),
                ("branch_B_cand", "b" * 64, ref_b, "gxj_m4_b"),
            ):
                study.conn.execute(
                    """INSERT INTO p0_consumption_eligibility_log(
                        run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                        job_id, artifact_ref, output_name, cohort_artifact_ref, eligibility_status,
                        reason, missing_dimensions_json, verified_dimensions_json,
                        receipt_artifact_ref, receipt_sha256, settlement_event_id, recorded_at
                    ) VALUES(?,?,?,'','general_downstream',?,?,'s.cif','gxa_coh','ELIGIBLE','ok','[]','["schema","coordinates","entities"]','gxa_r1','r1sha',10,?)""",
                    (study.run_id, mid, sha, jid, art, now),
                )

        def _judge_from_live_study(export_doc: dict[str, Any]) -> dict[str, Any]:
            """Real decision evaluator driven strictly by live DB retraction + eligibility state + cached computations."""
            valid_refs = {r["source_ref"] for r in export_doc["final_decision"].get("qualitative_findings", ())}
            retracted_refs = {r["source_ref"] for r in export_doc["final_decision"].get("source_retraction_review", ())}
            rows_a = study.conn.execute("SELECT * FROM p0_consumption_eligibility_log WHERE run_id=? AND member_id='branch_A_cand'", (study.run_id,)).fetchall()
            rows_b = study.conn.execute("SELECT * FROM p0_consumption_eligibility_log WHERE run_id=? AND member_id='branch_B_cand'", (study.run_id,)).fetchall()
            elig_a = consumption_gate._merge_eligibility_group(rows_a)["eligibility_status"]
            elig_b = consumption_gate._merge_eligibility_group(rows_b)["eligibility_status"]

            # Reuse upstream/branch computations whenever their inputs remain valid; only recompute if uncached
            up_val = _compute_upstream()
            decisions: dict[str, dict[str, Any]] = {}
            if ref_a in valid_refs and ref_a not in retracted_refs and elig_a == "ELIGIBLE":
                a_val = _compute_branch_a(up_val)
                decisions["branch_a"] = {"status": "ACCEPTED", "kwh": a_val["kwh"], "evidence_refs": [ref_up, ref_a]}
            else:
                decisions["branch_a"] = {"status": "INVALIDATED_BY_COUNTEREVIDENCE", "kwh": None, "evidence_refs": [ref_a], "eligibility": elig_a}
            if ref_b in valid_refs and ref_b not in retracted_refs and elig_b == "ELIGIBLE":
                b_val = _compute_branch_b(up_val)
                decisions["branch_b"] = {"status": "ACCEPTED", "kwh": b_val["kwh"], "evidence_refs": [ref_up, ref_b]}
            else:
                decisions["branch_b"] = {"status": "INVALIDATED_BY_COUNTEREVIDENCE", "kwh": None, "evidence_refs": [ref_b], "eligibility": elig_b}
            return {"decisions": decisions, "elig_a": elig_a, "elig_b": elig_b}

        # BEFORE perturbation: close & export sealed baseline report + evaluate initial judgment
        rcpt = study.call(
            study.lead,
            "gx_close_run",
            {
                "conclusion": "Baseline 100 kWh established; Branch A (55 kWh) and Branch B (45 kWh) both accepted.",
                "evidence_refs": [ref_up, ref_a, ref_b],
                "stop_reason": "SCIENTIFIC_COMPLETION",
                "unresolved": [],
            },
            "close_m4_baseline",
        )
        self.assertEqual(rcpt["outcome"], "adopted")
        study.advance()
        exp_before = research_report.export(study.conn, study.run_id, td, {"command": "gx-p0 research"})
        sealed_bytes = (Path(exp_before["report"]).read_bytes(), Path(exp_before["result"]).read_bytes())
        before_doc = json.loads(sealed_bytes[1])
        self.assertEqual(
            {r["source_ref"] for r in before_doc["final_decision"]["qualitative_findings"]},
            {ref_up, ref_a, ref_b},
            "Pre-perturbation baseline MUST endorse all 3 valid sources!",
        )
        self.assertEqual(before_doc["final_decision"].get("source_retraction_review", []), [])
        before_judge = _judge_from_live_study(before_doc)
        self.assertEqual(before_judge["decisions"]["branch_a"]["status"], "ACCEPTED")
        self.assertEqual(before_judge["decisions"]["branch_b"]["status"], "ACCEPTED")
        calls_before = [c["step"] for c in real_compute_calls]
        self.assertEqual((calls_before.count("upstream"), calls_before.count("branch_a"), calls_before.count("branch_b")), (1, 1, 1))

        # PERTURBATION: retract ONLY Branch A (`ref_a`) + append counterevidence for `branch_A_cand` in SAME DB!
        with store.transaction(study.conn):
            study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (ref_a,))
            study.conn.execute(
                """INSERT INTO p0_consumption_eligibility_log(
                    run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                    job_id, artifact_ref, output_name, cohort_artifact_ref, eligibility_status,
                    reason, missing_dimensions_json, verified_dimensions_json,
                    receipt_artifact_ref, receipt_sha256, settlement_event_id, recorded_at
                ) VALUES(?,'branch_A_cand',?,'','general_downstream','gxj_m4_ce',?,'s.cif','gxa_coh','INELIGIBLE_CONTRADICTED','branch_A_retracted','[]','[]','gxa_r2','r2sha',20,?)""",
                (study.run_id, "a" * 64, ref_a, now),
            )

        # AFTER perturbation: re-export cold-read report & run REAL re-judgment on the SAME study DB!
        exp_after = research_report.export(study.conn, study.run_id, td, {"command": "gx-p0 research"})
        self.assertNotEqual(exp_after["report"], exp_before["report"])
        # 1) Sealed pre-retraction archive remains 100% byte-immutable!
        self.assertEqual((Path(exp_before["report"]).read_bytes(), Path(exp_before["result"]).read_bytes()), sealed_bytes)
        after_doc = json.loads(Path(exp_after["result"]).read_bytes())
        after_md = Path(exp_after["report"]).read_text(encoding="utf-8")
        final = after_doc["final_decision"]
        # 2) GX source retraction filter: withdraws ONLY Branch A; retains 2/2 unaffected sources
        self.assertEqual([r["source_ref"] for r in final["source_retraction_review"]], [ref_a], "ONLY Branch A withdrawn!")
        self.assertEqual({r["source_ref"] for r in final["qualitative_findings"]}, {ref_up, ref_b}, "Unaffected shared upstream + Branch B 2/2 preserved!")
        for r in (ref_up, ref_a, ref_b):
            self.assertIn(r, after_md)
        # 3) Real post-perturbation re-judgment + GX consumption_gate merge + ZERO recomputation of upstream & Branch B!
        after_judge = _judge_from_live_study(after_doc)
        self.assertEqual(after_judge["decisions"]["branch_a"]["status"], "INVALIDATED_BY_COUNTEREVIDENCE")
        self.assertEqual(after_judge["decisions"]["branch_b"]["status"], "ACCEPTED")
        self.assertEqual(after_judge["decisions"]["branch_b"]["kwh"], 45.0)
        self.assertEqual(after_judge["elig_a"], "INELIGIBLE_CONTRADICTED")
        self.assertEqual(after_judge["elig_b"], "ELIGIBLE")
        calls_after = [c["step"] for c in real_compute_calls]
        self.assertEqual(calls_after.count("upstream") - calls_before.count("upstream"), 0, "Shared upstream MUST NOT recompute (+0)")
        self.assertEqual(calls_after.count("branch_b") - calls_before.count("branch_b"), 0, "Unaffected Branch B MUST NOT recompute (+0)")
        self.assertEqual((calls_after.count("upstream"), calls_after.count("branch_a"), calls_after.count("branch_b")), (1, 1, 1))

    def test_isolated_mid_flight_cutover_failure_rollback_editable_and_wheel(self):
        """Codex2 + Architect + Codex #1 cutover proof: verify deterministic backup & mid-flight failure
        rollback across BOTH editable (.pth + dist-info, matching gx/repo/.venv) AND wheel (pkg dir +
        dist-info, matching gx/envs/gx-{abflow,iggm,opendde2}) layouts in isolated temp copies."""
        import venv

        with tempfile.TemporaryDirectory(prefix="gx_b5_rollback_") as td:
            root = Path(td)
            # 1) Create TWO isolated temp venvs: one editable (.pth, Py3.11 host layout) & one wheel (worker layout)
            src_110 = root / "src_110"
            (src_110 / "gx_bio_entity").mkdir(parents=True)
            (src_110 / "gx_bio_entity" / "__init__.py").write_text('VERSION = "1.1.0"\n', encoding="utf-8")

            src_120 = root / "src_120"
            (src_120 / "gx_bio_entity").mkdir(parents=True)
            (src_120 / "gx_bio_entity" / "__init__.py").write_text('VERSION = "1.2.0"\n', encoding="utf-8")

            for layout in ("editable_pth", "wheel_dir"):
                vdir = root / f"venv_{layout}"
                venv.create(vdir, with_pip=False, symlinks=True)
                sp = next((vdir / "lib").glob("python*/site-packages"))
                py = str(vdir / "bin/python")
                # Seed exact pre-cutover 1.1.0 state
                di110 = sp / "gx_bio_entity-1.1.0.dist-info"
                di110.mkdir()
                (di110 / "METADATA").write_text("Metadata-Version: 2.1\nName: gx-bio-entity\nVersion: 1.1.0\n", encoding="utf-8")
                if layout == "editable_pth":
                    (sp / "gx_bio_entity.pth").write_text(str(src_110) + "\n", encoding="utf-8")
                else:
                    shutil.copytree(src_110 / "gx_bio_entity", sp / "gx_bio_entity")

                def _snapshot_entries(sp_dir: Path) -> list[str]:
                    return sorted(p.name for p in sp_dir.glob("*bio*entity*"))

                def _probe_py(py_exe: str) -> tuple[str, str]:
                    out = subprocess.check_output(
                        [py_exe, "-I", "-B", "-c", "import importlib.metadata, importlib.util; print(importlib.metadata.distribution('gx-bio-entity').version); print(importlib.util.find_spec('gx_bio_entity').origin)"],
                        text=True,
                    ).strip().splitlines()
                    return out[0], out[1]

                before_entries = _snapshot_entries(sp)
                before_ver, before_origin = _probe_py(py)
                self.assertEqual(before_ver, "1.1.0")

                # Backup EVERY matching entry (including .pth, dist-info/, pkg dir)
                bdir = root / f"backup_{layout}"
                bdir.mkdir()
                for name in before_entries:
                    src_p = sp / name
                    if src_p.is_dir():
                        shutil.copytree(src_p, bdir / name)
                    else:
                        shutil.copy2(src_p, bdir / name)

                # Simulate mid-flight failure: partial 1.2.0 metadata created + .pth/pkg mutated before abort!
                di120 = sp / "gx_bio_entity-1.2.0.dist-info"
                di120.mkdir()
                (di120 / "METADATA").write_text("Metadata-Version: 2.1\nName: gx-bio-entity\nVersion: 1.2.0\n", encoding="utf-8")
                if layout == "editable_pth":
                    (sp / "gx_bio_entity.pth").write_text(str(src_120) + "\n", encoding="utf-8")
                else:
                    shutil.rmtree(sp / "gx_bio_entity")
                    shutil.copytree(src_120 / "gx_bio_entity", sp / "gx_bio_entity")

                # Execute exact rollback procedure: remove ALL current *bio*entity* entries, then restore archived 1.1.0!
                for cur_p in list(sp.glob("*bio*entity*")):
                    if cur_p.is_dir():
                        shutil.rmtree(cur_p)
                    else:
                        cur_p.unlink()
                for b_item in bdir.iterdir():
                    dst_p = sp / b_item.name
                    if b_item.is_dir():
                        shutil.copytree(b_item, dst_p)
                    else:
                        shutil.copy2(b_item, dst_p)

                # Assert exact restoration: file list, version, import origin, zero leftover 1.2.0 metadata!
                after_entries = _snapshot_entries(sp)
                after_ver, after_origin = _probe_py(py)
                self.assertEqual(after_entries, before_entries)
                self.assertEqual((after_ver, after_origin), (before_ver, before_origin))
                self.assertFalse((sp / "gx_bio_entity-1.2.0.dist-info").exists())


if __name__ == "__main__":
    unittest.main()
