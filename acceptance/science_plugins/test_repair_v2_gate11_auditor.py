#!/usr/bin/env python3
"""Comprehensive test suite for Repair 3 (Gate 11 Single-Run Independent Auditor).

Covers:
  - AST pure-stdlib enforcement (zero gx_core or plugin imports)
  - All 6 mandatory negative tamper/missing injections (strict FAIL)
  - Positive strict-mode tests: negative studies (Stage-1 & Stage-2), zero subagents,
    verified delegated subagent, retry deduplication & full 5-bucket candidate classification,
    raw-float threshold precision (no premature rounding), branch_version_verification,
    and secret sanitization
  - Historical archive run support + cold-reopen check (+0 jobs, +0 model turns,
    HISTORICAL_UNCOLLECTED, strict_v2_verdict == HISTORICAL_INCOMPLETE)
  - acceptance/run_suites.sh negative injection & multi-block unittest aggregation
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDITOR_PATH = Path(__file__).resolve().parent / "audit_macrocycle_capstone.py"
RUN_SUITES_PATH = REPO_ROOT / "acceptance" / "run_suites.sh"

# Import auditor directly without touching gx_core
if str(AUDITOR_PATH.parent) not in sys.path:
    sys.path.insert(0, str(AUDITOR_PATH.parent))
import audit_macrocycle_capstone as auditor  # noqa: E402


AA1_TO_3 = {
    "A": "ALA", "R": "ARG", "N": "ASN", "D": "ASP", "C": "CYS",
    "Q": "GLN", "E": "GLU", "G": "GLY", "H": "HIS", "I": "ILE",
    "L": "LEU", "K": "LYS", "M": "MET", "F": "PHE", "P": "PRO",
    "S": "SER", "T": "THR", "W": "TRP", "Y": "TYR", "V": "VAL",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _make_complex_mmcif(
    binder_seq: str,
    *,
    closure_bond_A: float = 1.33,
    include_struct_conn: bool = True,
    forbidden_dist_A: float = 12.0,
    hotspot_dist_A: float = 3.2,
    binder_shift: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> str:
    """Build a valid, deterministic, clash-free 2-chain mmCIF (target A + cyclic binder B).

    Target chain A has 4 residues:
      A:10 ALA (hotspot, placed so closest atom to binder CA[0] is hotspot_dist_A)
      A:11 GLY (neutral scaffold)
      A:12 VAL (neutral scaffold)
      A:160 SER (forbidden residue, placed so exact min heavy-atom distance to binder is forbidden_dist_A)

    Binder chain B lies on a regular polygon ring of radius R so non-adjacent atoms never clash (>2.5 A),
    with terminal C(last)-N(first) distance == closure_bond_A exactly!
    """
    n = len(binder_seq)
    assert n >= 6
    sx, sy, sz = binder_shift

    # Place binder ring centered at (sx, sy, sz) in the z=sz plane, radius R=7.0 A
    # Leave an exact gap for N(first) and C(last) so dist(C_last, N_first) == closure_bond_A exactly.
    radius = 7.0
    lines = [
        "data_macrocycle_test",
        "#",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.pdbx_PDB_ins_code",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    atom_id = 1

    def add_atom(ch: str, lseq: int, aseq: int, comp: str, aname: str, elem: str, x: float, y: float, z: float) -> None:
        nonlocal atom_id
        lines.append(
            f"ATOM {atom_id} {elem} {aname} . {comp} {ch} {lseq} ? "
            f"{x:.6f} {y:.6f} {z:.6f} 1.00 {aseq} {comp} {ch} 1"
        )
        atom_id += 1

    # Construct binder coordinates first so we know exact binder heavy-atom bounding box
    binder_atoms_by_res: list[tuple[int, str, list[tuple[str, str, float, float, float]]]] = []
    # Distribute residues cleanly around circle; place N(0) at (R, +d/2, 0) and C(n-1) at (R, -d/2, 0)
    # so dist(C_last, N_first) == closure_bond_A to full float precision!
    half_gap = closure_bond_A / 2.0
    for idx, aa in enumerate(binder_seq):
        comp = AA1_TO_3.get(aa, "ALA")
        theta = 2.0 * math.pi * (idx + 0.5) / n
        cx = sx + radius * math.cos(theta)
        cy = sy + radius * math.sin(theta)
        cz = sz
        tx, ty = -math.sin(theta), math.cos(theta)
        if idx == 0:
            n_pt = (sx + radius, sy + half_gap, sz)
        else:
            n_pt = (cx - 0.55 * tx, cy - 0.55 * ty, cz)
        ca_pt = (cx, cy, cz)
        if idx == n - 1:
            c_pt = (sx + radius, sy - half_gap, sz)
        else:
            c_pt = (cx + 0.55 * tx, cy + 0.55 * ty, cz)
        o_pt = (c_pt[0], c_pt[1], c_pt[2] + 1.23)
        binder_atoms_by_res.append((
            idx + 1,
            comp,
            [("N", "N", *n_pt), ("CA", "C", *ca_pt), ("C", "C", *c_pt), ("O", "O", *o_pt)],
        ))

    # Binder max x is at (sx + radius, sy +/- half_gap, sz) for N(0) and C(n-1),
    # and all other binder atoms have x <= sx + radius, z in [sz, sz + 1.23].
    # Place target chain A residues cleanly:
    # - A:10 ALA (hotspot) at z = sz - hotspot_dist_A directly beneath N(0) = (sx + radius, sy + half_gap, sz)
    #   (Wait: if binder_shift shifts binder away in Stage-2, target stays fixed at base frame!)
    #   Let's keep target fixed at base coordinates (independent of binder_shift unless needed):
    #   When binder_shift == (0,0,0), binder z_min == 0.0 and binder y_max == radius (approx),
    #   binder max_x == radius at (radius, +/- half_gap, 0.0) and z_max == 1.23.
    #   Place A:160 SER (forbidden) directly below (radius, +half_gap, 0.0) along +X or -Z?
    #   Even cleaner: place A:160 SER atoms at x = sx + radius + forbidden_dist_A, y = sy + half_gap, z = sz
    #   and second/third atoms further away in +X so exact min distance from binder to A:160 SER is EXACTLY forbidden_dist_A!
    #   Wait: check that no binder atom has x > sx + radius!
    #   Because radius*cos(theta) + 0.55*(-sin(theta)) could slightly exceed radius near theta~0,
    #   let's place A:160 SER along -Z below CA(0), where ALL binder atoms have z >= sz!
    #   All binder atoms have z in {sz, sz + 1.23}, and N(0) is at (sx + radius, sy + half_gap, sz)!
    #   So a point at (sx + radius, sy + half_gap, sz - forbidden_dist_A) has exact minimum distance == forbidden_dist_A
    #   to N(0), and distance >= forbidden_dist_A to EVERY binder atom!
    #   Similarly, place A:10 ALA (hotspot) along -Z below CA(n//2) = (sx + radius*cos(t_mid), sy + radius*sin(t_mid), sz)
    #   at z = sz - hotspot_dist_A! Since CA(n//2) is on the opposite side of the 14 A diameter ring from N(0),
    #   A:10 and A:160 are >14 A apart and never interfere!
    #   For non-zero binder_shift, keep target at base (0,0,0) frame so target Kabsch alignment works identically,
    #   while computing distances accurately!
    t_mid = 2.0 * math.pi * ((n // 2) + 0.5) / n
    hot_x = radius * math.cos(t_mid)
    hot_y = radius * math.sin(t_mid)
    t_0 = 2.0 * math.pi * 0.5 / n
    ca0_x = radius * math.cos(t_0)
    ca0_y = radius * math.sin(t_0)
    # Target residue A:10 (hotspot) — fixed in target frame directly below CA(n//2)
    add_atom("A", 1, 10, "ALA", "N", "N", hot_x - 1.2, hot_y, -hotspot_dist_A - 1.0)
    add_atom("A", 1, 10, "ALA", "CA", "C", hot_x, hot_y, -hotspot_dist_A)
    add_atom("A", 1, 10, "ALA", "C", "C", hot_x + 1.2, hot_y, -hotspot_dist_A - 1.0)
    # Target residue A:11 (neutral scaffold)
    add_atom("A", 2, 11, "GLY", "N", "N", -18.0, -5.0, -15.0)
    add_atom("A", 2, 11, "GLY", "CA", "C", -17.0, -5.0, -15.0)
    add_atom("A", 2, 11, "GLY", "C", "C", -16.0, -5.0, -15.0)
    # Target residue A:12 (neutral scaffold)
    add_atom("A", 3, 12, "VAL", "N", "N", -15.0, 5.0, -20.0)
    add_atom("A", 3, 12, "VAL", "CA", "C", -14.0, 5.0, -20.0)
    add_atom("A", 3, 12, "VAL", "C", "C", -13.0, 5.0, -20.0)
    # Target residue A:160 (forbidden SER) — fixed in target frame directly below CA(0)
    # (independent of closure_bond_A and binder_shift so target chain A is 100% rigid across stages!)
    fz = -forbidden_dist_A
    add_atom("A", 4, 160, "SER", "N", "N", ca0_x + 1.2, ca0_y, fz - 1.0)
    add_atom("A", 4, 160, "SER", "CA", "C", ca0_x, ca0_y, fz)
    add_atom("A", 4, 160, "SER", "C", "C", ca0_x + 1.2, ca0_y + 1.0, fz - 1.0)

    # Emit binder chain B
    for seq_i, comp, atoms in binder_atoms_by_res:
        for aname, elem, x, y, z in atoms:
            add_atom("B", seq_i, seq_i, comp, aname, elem, x, y, z)

    if include_struct_conn:
        first_comp = AA1_TO_3.get(binder_seq[0], "ALA")
        last_comp = AA1_TO_3.get(binder_seq[-1], "ALA")
        lines.extend([
            "#",
            "loop_",
            "_struct_conn.id",
            "_struct_conn.conn_type_id",
            "_struct_conn.ptnr1_label_asym_id",
            "_struct_conn.ptnr1_label_comp_id",
            "_struct_conn.ptnr1_label_seq_id",
            "_struct_conn.ptnr1_label_atom_id",
            "_struct_conn.ptnr1_auth_asym_id",
            "_struct_conn.ptnr1_auth_comp_id",
            "_struct_conn.ptnr1_auth_seq_id",
            "_struct_conn.ptnr1_symmetry",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_comp_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
            "_struct_conn.ptnr2_auth_asym_id",
            "_struct_conn.ptnr2_auth_comp_id",
            "_struct_conn.ptnr2_auth_seq_id",
            "_struct_conn.ptnr2_symmetry",
            "_struct_conn.pdbx_dist_value",
            f"covale1 covale B {last_comp} {n} C B {last_comp} {n} 1_555 "
            f"B {first_comp} 1 N B {first_comp} 1 1_555 {closure_bond_A:.4f}",
            "#",
        ])
    return "\n".join(lines) + "\n"


def _make_target_only_mmcif() -> str:
    return (
        "data_target_only\n#\nloop_\n"
        "_atom_site.group_PDB\n_atom_site.id\n_atom_site.type_symbol\n_atom_site.label_atom_id\n"
        "_atom_site.label_alt_id\n_atom_site.label_comp_id\n_atom_site.label_asym_id\n"
        "_atom_site.label_seq_id\n_atom_site.pdbx_PDB_ins_code\n_atom_site.Cartn_x\n"
        "_atom_site.Cartn_y\n_atom_site.Cartn_z\n_atom_site.occupancy\n_atom_site.auth_seq_id\n"
        "_atom_site.auth_comp_id\n_atom_site.auth_asym_id\n_atom_site.pdbx_PDB_model_num\n"
        "ATOM 1 C CA . ALA A 1 ? -7.0 0.0 -3.2 1.00 10 ALA A 1\n"
        "ATOM 2 C CA . GLY A 2 ? -17.0 -5.0 -15.0 1.00 11 GLY A 1\n"
        "ATOM 3 C CA . VAL A 3 ? -14.0 5.0 -20.0 1.00 12 VAL A 1\n"
        "ATOM 4 C CA . SER A 4 ? 7.0 0.665 -12.0 1.00 160 SER A 1\n#\n"
    )


def _make_topology_evidence(bond_raw: float, conn_present: bool, seq: str) -> dict[str, Any]:
    bond_ok = 1.28 <= bond_raw <= 1.38
    return {
        "schema": "gx.topology_evidence/1",
        "chemistry": "head_to_tail_amide",
        "closed": bool(bond_ok and conn_present),
        "sources": {
            "declared_cyclic_spec": {"source": "declared_cyclic_spec", "cyclic": True, "passed": True},
            "mmcif_struct_conn": {
                "source": "mmcif_struct_conn",
                "present": conn_present,
                "declared_connections": 1 if conn_present else 0,
                "passed": conn_present,
            },
            "3d_bond_geometry": {
                "source": "3d_bond_geometry",
                "raw_distance_angstrom": bond_raw,
                "bond_in_range": bond_ok,
                "passed": bond_ok,
            },
            "polymer_sequence_continuity": {
                "source": "polymer_sequence_continuity",
                "canonical_entity_key": auditor.canonical_entity_key_for(seq, "head_to_tail_amide"),
                "passed": True,
            },
        },
    }


def _init_db(db_path: Path, *, include_v2_tables: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            project_ref TEXT NOT NULL,
            objective TEXT NOT NULL,
            status TEXT NOT NULL,
            inputs_json TEXT NOT NULL DEFAULT '{}',
            host_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE v6_goals (
            run_id TEXT PRIMARY KEY,
            goal TEXT NOT NULL,
            goal_version INTEGER NOT NULL DEFAULT 1,
            capabilities_json TEXT NOT NULL DEFAULT '[]',
            materials_json TEXT NOT NULL DEFAULT '[]',
            limits_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'OPEN',
            stop_decision_ref TEXT
        );
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            path_id TEXT,
            task_id TEXT,
            job_attempt INTEGER NOT NULL DEFAULT 1,
            capability_id TEXT NOT NULL,
            capability_version TEXT NOT NULL,
            env_id TEXT,
            status TEXT NOT NULL,
            input_manifest_ref TEXT,
            submit_intent_json TEXT NOT NULL DEFAULT '{}',
            outcome_json TEXT NOT NULL DEFAULT '{}',
            exit_code INTEGER,
            created_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE TABLE artifacts (
            artifact_ref TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            path_id TEXT,
            task_id TEXT,
            job_id TEXT,
            kind TEXT NOT NULL,
            namespace TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            media_type TEXT,
            bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            origin TEXT,
            published INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE p0_execution_manifests (
            job_id TEXT PRIMARY KEY,
            admission_json TEXT NOT NULL,
            admission_sha256 TEXT NOT NULL,
            completion_json TEXT,
            completion_sha256 TEXT
        );
        CREATE TABLE v6_decisions (
            decision_ref TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            task_id TEXT,
            thread_id TEXT,
            turn_id TEXT,
            call_id TEXT,
            request_json TEXT NOT NULL,
            receipt_json TEXT NOT NULL
        );
        CREATE TABLE v6_nodes (
            node_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            branch_id TEXT,
            version INTEGER DEFAULT 1,
            decision_ref TEXT,
            spec_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL,
            job_id TEXT,
            result_ref TEXT
        );
        CREATE TABLE v62_modules (
            module_instance_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            branch_id TEXT NOT NULL,
            module_id TEXT NOT NULL,
            module_version TEXT NOT NULL DEFAULT '1',
            goal_version INTEGER NOT NULL DEFAULT 1,
            round INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL,
            snapshot_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE v62_module_reports (
            module_instance_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            report_ref TEXT NOT NULL,
            receipt_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE p0_roots (
            root_key TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            task_id TEXT,
            role TEXT NOT NULL,
            pool_id TEXT,
            seat_category TEXT,
            provider TEXT,
            model TEXT NOT NULL,
            effort TEXT NOT NULL DEFAULT 'high',
            state TEXT NOT NULL DEFAULT 'bound',
            thread_id TEXT UNIQUE
        );
        CREATE TABLE p0_root_turn_usage (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            terminal_status TEXT,
            total_tokens INTEGER DEFAULT 1000,
            metering_reason TEXT,
            PRIMARY KEY (thread_id, turn_id)
        );
        CREATE TABLE p0_usage_host_histories (
            thread_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            root_id TEXT NOT NULL,
            path TEXT,
            PRIMARY KEY (thread_id, run_id)
        );
        CREATE TABLE p0_scope_seats (
            run_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            pool_id TEXT NOT NULL,
            model_provider TEXT NOT NULL,
            model TEXT NOT NULL,
            reasoning_effort TEXT NOT NULL DEFAULT 'high',
            seat_category TEXT NOT NULL,
            role TEXT NOT NULL,
            PRIMARY KEY (run_id, scope)
        );
        CREATE TABLE p0_report_handoffs (
            report_ref TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            module_instance_id TEXT NOT NULL,
            report_status TEXT NOT NULL DEFAULT 'COMPLETE',
            handoff_state TEXT NOT NULL,
            pool_id TEXT,
            seat_category TEXT,
            provider TEXT,
            model TEXT,
            adopted_decision_ref TEXT
        );
        CREATE TABLE p0_report_handoff_transitions (
            run_id TEXT NOT NULL,
            report_ref TEXT NOT NULL,
            module_instance_id TEXT NOT NULL,
            state TEXT NOT NULL,
            thread_id TEXT,
            turn_id TEXT,
            at TEXT NOT NULL,
            PRIMARY KEY (run_id, report_ref, state)
        );
        CREATE TABLE p0_native_child_meters (
            child_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            root_id TEXT NOT NULL,
            parent_id TEXT NOT NULL,
            owner_turn TEXT NOT NULL,
            metadata_verified INTEGER NOT NULL DEFAULT 0,
            awaiting_turn INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE p0_native_child_usage (
            child_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            owner_turn TEXT NOT NULL,
            total_tokens INTEGER DEFAULT 500,
            terminal INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (child_id, turn_id)
        );
        CREATE TABLE v6_saved_recipes (
            reference TEXT PRIMARY KEY,
            digest TEXT NOT NULL,
            definition_json TEXT NOT NULL DEFAULT '{}',
            source_run TEXT NOT NULL,
            sources_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,
            actor TEXT NOT NULL,
            subject_kind TEXT,
            subject_id TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    if include_v2_tables:
        conn.execute(
            """
            CREATE TABLE p0_report_handoff_facts (
                fact_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                report_ref TEXT NOT NULL,
                module_instance_id TEXT NOT NULL,
                fact_key TEXT NOT NULL,
                verified INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'VERIFIED'
            )
            """
        )
    conn.commit()
    return conn


class CapstoneFixtureBuilder:
    """Helper to materialize realistic synthetic macrocycle Runs (v2 or historical @1)."""

    def __init__(self, state_dir: Path, *, include_v2_tables: bool = True) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = state_dir / "gx.db"
        self.conn = _init_db(self.db_path, include_v2_tables=include_v2_tables)
        self.include_v2_tables = include_v2_tables
        self._seq_id = 0

    def close(self) -> None:
        self.conn.close()

    def _next_id(self, prefix: str) -> str:
        self._seq_id += 1
        return f"{prefix}_{self._seq_id:04d}"

    def write_artifact(
        self,
        run_id: str,
        *,
        rel_path: str,
        content: bytes | str,
        kind: str,
        job_id: str | None = None,
        namespace: str | None = None,
        artifact_ref: str | None = None,
        origin: str = "JOB_OUTPUT",
    ) -> dict[str, Any]:
        aref = artifact_ref or self._next_id("gxa")
        ns = namespace or (f"{run_id}/jobs/{job_id}" if job_id else f"{run_id}/inputs")
        raw = content.encode("utf-8") if isinstance(content, str) else content
        sha = _sha256_bytes(raw)
        disk_path = self.state_dir / "artifacts" / ns / rel_path
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_bytes(raw)
        self.conn.execute(
            "INSERT INTO artifacts(artifact_ref,run_id,job_id,kind,namespace,rel_path,bytes,sha256,origin,published,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,1,'2026-11-29T00:00:00Z')",
            (aref, run_id, job_id, kind, ns, rel_path, len(raw), sha, origin),
        )
        return {
            "artifact_ref": aref,
            "job_id": job_id,
            "namespace": ns,
            "rel_path": rel_path,
            "output_name": auditor.normalize_output_name(rel_path),
            "kind": kind,
            "bytes": len(raw),
            "sha256": sha,
            "runner_sha256": sha,
            "path": disk_path,
        }

    def write_rollout(
        self,
        run_id: str,
        *,
        thread_id: str,
        turn_id: str,
        provider: str,
        model: str,
        pool_id: str = "kimi",
        include_completion: bool = True,
        include_response: bool = True,
        session_id: str | None = None,
        parent_thread_id: str | None = None,
        delegated_child_ids: list[str] | None = None,
        write_file: bool = True,
    ) -> Path:
        home_sub = "codex_home_kimi" if pool_id == "kimi" else "codex_home_oauth"
        rpath = self.state_dir / home_sub / "sessions" / f"rollout-2026-{thread_id}.jsonl"
        if write_file:
            rpath.parent.mkdir(parents=True, exist_ok=True)
            meta_payload: dict[str, Any] = {
                "id": thread_id,
                "session_id": session_id or thread_id,
                "model_provider": provider,
            }
            if parent_thread_id:
                meta_payload["parent_thread_id"] = parent_thread_id
            rows: list[dict[str, Any]] = [
                {"type": "session_meta", "payload": meta_payload},
                {"type": "event_msg", "timestamp": "2026-11-29T00:00:01Z", "payload": {"type": "turn_started", "turn_id": turn_id}},
                {"type": "turn_context", "timestamp": "2026-11-29T00:00:01Z", "payload": {"turn_id": turn_id, "model": model}},
            ]
            if include_response:
                rows.append({
                    "type": "token_usage_record",
                    "timestamp": "2026-11-29T00:00:02Z",
                    "payload": {"turn_id": turn_id, "thread_id": thread_id, "response_id": f"resp_{turn_id}"},
                })
            for cid in (delegated_child_ids or []):
                rows.append({
                    "type": "event_msg",
                    "timestamp": "2026-11-29T00:00:02Z",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": turn_id,
                        "item": {
                            "type": "collabAgentToolCall",
                            "id": f"call_spawn_{cid}",
                            "tool": "spawnAgent",
                            "receiverThreadIds": [cid],
                        },
                    },
                })
            if include_completion:
                rows.append({
                    "type": "event_msg",
                    "timestamp": "2026-11-29T00:00:03Z",
                    "payload": {"type": "turn_complete", "turn_id": turn_id},
                })
            rpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            self.conn.execute(
                "INSERT OR REPLACE INTO p0_usage_host_histories(thread_id,run_id,root_id,path) VALUES(?,?,?,?)",
                (thread_id, run_id, session_id or thread_id, str(rpath)),
            )
        return rpath

    def add_job_with_manifest(
        self,
        run_id: str,
        *,
        capability_id: str,
        capability_version: str,
        status: str,
        inputs: list[dict[str, Any]],
        output_declarations: list[dict[str, Any]],
        outputs: list[dict[str, Any]],
        parameters: dict[str, Any] | None = None,
        job_id: str | None = None,
        branch_version_verification: Any = None,
        include_bvv: bool = True,
    ) -> str:
        jid = job_id or self._next_id("gxj")
        input_pins = [{"role": i["role"], "artifact_ref": i["artifact_ref"], "sha256": i["sha256"], "bytes": i.get("bytes", 0)} for i in inputs]
        in_manifest = self.write_artifact(
            run_id,
            rel_path=f"manifests/{jid}-inputs.json",
            content=json.dumps({"inputs": input_pins}),
            kind="input_manifest",
            origin="SYSTEM",
        )
        adm: dict[str, Any] = {
            "schema": "gx.execution-manifest.admission/2",
            "job_id": jid,
            "run_id": run_id,
            "capability": {"id": capability_id, "version": capability_version},
            "inputs": input_pins,
            "input_manifest": {"artifact_ref": in_manifest["artifact_ref"], "sha256": in_manifest["sha256"]},
            "parameters": parameters or {},
            "output_declarations": output_declarations,
        }
        if include_bvv:
            adm["branch_version_verification"] = (
                branch_version_verification if branch_version_verification is not None
                else {"verified": True, "status": "VERIFIED", "branch_version": 1}
            )
        adm_json = _canonical_json(adm)
        adm_sha = _sha256_bytes(adm_json.encode("utf-8"))
        out_entries = [
            {
                "output_name": o["output_name"],
                "artifact_ref": o["artifact_ref"],
                "kind": o["kind"],
                "sha256": o["sha256"],
                "runner_sha256": o["sha256"],
                "bytes": o["bytes"],
            }
            for o in outputs
        ]
        comp = {
            "schema": "gx.execution-manifest.completion/2",
            "admission_sha256": adm_sha,
            "job_id": jid,
            "status": status,
            "outputs": out_entries,
            "logs": [],
        }
        comp_json = _canonical_json(comp)
        comp_sha = _sha256_bytes(comp_json.encode("utf-8"))
        self.conn.execute(
            "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,input_manifest_ref,submit_intent_json,outcome_json,exit_code,created_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,'2026-11-29T00:00:00Z','2026-11-29T00:01:00Z')",
            (
                jid,
                run_id,
                capability_id,
                capability_version,
                "control-plane-python",
                status,
                in_manifest["artifact_ref"],
                _canonical_json({"parameters": parameters or {}}),
                _canonical_json({"outputs": out_entries}),
            ),
        )
        self.conn.execute(
            "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
            (jid, adm_json, adm_sha, comp_json, comp_sha),
        )
        return jid

    def build_complete_run(
        self,
        run_id: str,
        *,
        version: str = "2",
        include_stage2: bool = True,
        stage1_reject: bool = False,
        stage1_forb_dist: float = 12.0,
        stage1_bond: float = 1.33,
        stage1_dishonest_pass: bool = False,
        stage2_reject: bool = False,
        stage2_forb_dist: float = 12.0,
        stage2_bond: float = 1.32,
        stage2_shift: tuple[float, float, float] = (0.0, 0.0, 0.0),
        write_rollouts: bool = True,
        include_bvv: bool = True,
        bvv_value: Any = None,
        include_handoff_facts: bool = True,
        subagent_id: str | None = None,
        subagent_verified: int = 1,
        write_subagent_rollout: bool = True,
        binder_seq: str = "TVTVNGVTVRTPTG",
        goal_status: str = "CLOSED",
    ) -> dict[str, Any]:
        """Populate a full 4-stage (or negative-study) single Run and return all IDs & artifact refs."""
        is_v2 = (version == "2")
        cohort_schema = "gx.candidate_cohort/2" if is_v2 else "gx.candidate_cohort/1"
        self.conn.execute(
            "INSERT INTO runs(run_id,project_ref,objective,status,inputs_json,host_json,created_at,updated_at) "
            "VALUES(?,'proj','Macrocycle capstone','COMPLETED','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:10:00Z')",
            (run_id,),
        )
        self.conn.execute(
            "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,status) VALUES(?,'Macrocycle capstone',1,'[]',?)",
            (run_id, goal_status),
        )

        # Native root + completed turn + optional subagent
        lead_thread = f"thr_lead_{run_id}"
        lead_turn = f"turn_lead_{run_id}"
        self.conn.execute(
            "INSERT INTO p0_roots(root_key,run_id,role,pool_id,seat_category,provider,model,effort,state,thread_id) "
            "VALUES(?,?, 'planner', 'kimi', 'run_lead', 'kimi', 'k3.1-pro', 'high', 'bound', ?)",
            (f"rk_{run_id}", run_id, lead_thread),
        )
        self.conn.execute(
            "INSERT INTO p0_scope_seats(run_id,scope,pool_id,model_provider,model,reasoning_effort,seat_category,role) "
            "VALUES(?,'run','kimi','kimi','k3.1-pro','high','run_lead','planner')",
            (run_id,),
        )
        self.conn.execute(
            "INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,total_tokens,metering_reason) "
            "VALUES(?,?,'completed',5000,NULL)",
            (lead_thread, lead_turn),
        )
        lead_rollout = self.write_rollout(
            run_id,
            thread_id=lead_thread,
            turn_id=lead_turn,
            provider="kimi",
            model="k3.1-pro",
            pool_id="kimi",
            delegated_child_ids=[subagent_id] if subagent_id else None,
            write_file=write_rollouts,
        )
        sub_rollout = None
        if subagent_id:
            self.conn.execute(
                "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn) "
                "VALUES(?,?,?,?,?,?,0)",
                (subagent_id, run_id, lead_thread, lead_thread, lead_turn, subagent_verified),
            )
            self.conn.execute(
                "INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,total_tokens,terminal) VALUES(?,?,?,400,1)",
                (subagent_id, f"turn_{subagent_id}", lead_turn),
            )
            sub_rollout = self.write_rollout(
                run_id,
                thread_id=subagent_id,
                turn_id=f"turn_{subagent_id}",
                provider="kimi",
                model="k3.1-pro",
                pool_id="kimi",
                session_id=lead_thread,
                parent_thread_id=lead_thread,
                write_file=write_subagent_rollout,
            )

        # Module + 3-state handoff
        mod_id = f"mod_{run_id}"
        rep_art = self.write_artifact(
            run_id,
            rel_path=f"reports/{mod_id}.json",
            content=json.dumps({"findings": [{"text": "Verified target spec"}], "sources": []}),
            kind="module_report_bundle",
            origin="HOST_PUT",
        )
        dec_art = self.write_artifact(
            run_id,
            rel_path=f"decisions/dec_{run_id}.json",
            content=json.dumps({"decision": {"evidence_refs": [rep_art["artifact_ref"]], "ops": []}}),
            kind="research_decision",
            origin="HOST_PUT",
        )
        self.conn.execute(
            "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,status,snapshot_json) "
            "VALUES(?,?,?,?,'molecular_design','COMPLETE','{\"materials\":[]}')",
            (mod_id, run_id, f"module:{mod_id}", f"br_{run_id}"),
        )
        self.conn.execute(
            "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,receipt_json) VALUES(?,?,?,?)",
            (mod_id, run_id, rep_art["artifact_ref"], _canonical_json({"report_sha256": rep_art["sha256"], "source_refs": []})),
        )
        self.conn.execute(
            "INSERT INTO v6_decisions(decision_ref,run_id,task_id,thread_id,turn_id,call_id,request_json,receipt_json) "
            "VALUES(?,?,'t1',?,?,'c1',?,?)",
            (
                dec_art["artifact_ref"], run_id, lead_thread, lead_turn,
                _canonical_json({"decision": {"evidence_refs": [rep_art["artifact_ref"]], "ops": []}}),
                _canonical_json({"resolved_ops": []}),
            ),
        )
        self.conn.execute(
            "INSERT INTO p0_report_handoffs(report_ref,run_id,module_instance_id,handoff_state,pool_id,seat_category,provider,model,adopted_decision_ref) "
            "VALUES(?,?,?,'LEAD_ADOPTED','kimi','compute_design','kimi','k3.1-pro',?)",
            (rep_art["artifact_ref"], run_id, mod_id, dec_art["artifact_ref"]),
        )
        for st in ("REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED"):
            self.conn.execute(
                "INSERT INTO p0_report_handoff_transitions(run_id,report_ref,module_instance_id,state,thread_id,turn_id,at) "
                "VALUES(?,?,?,?,?,?,'2026-11-29T00:05:00Z')",
                (run_id, rep_art["artifact_ref"], mod_id, st, lead_thread, lead_turn),
            )
        if self.include_v2_tables and include_handoff_facts:
            self.conn.execute(
                "INSERT INTO p0_report_handoff_facts(fact_id,run_id,report_ref,module_instance_id,fact_key,verified,status) "
                "VALUES(?,?,?,?,'target_spec_verified',1,'VERIFIED')",
                (f"fact_{run_id}", run_id, rep_art["artifact_ref"], mod_id),
            )

        # Ingested initial target structure
        in_target = self.write_artifact(
            run_id,
            rel_path="input-target.cif",
            content=_make_target_only_mmcif(),
            kind="mmcif_structure",
            origin="INGEST",
        )

        # Stage 0: macrocycle-target-prep
        jid_prep = self._next_id("gxj_prep")
        prep_cif = self.write_artifact(
            run_id, rel_path="files/prepared-target.cif", content=_make_target_only_mmcif(),
            kind="mmcif_structure", job_id=jid_prep,
        )
        target_spec_doc = {
            "schema": "gx.target_spec/1",
            "target_id": "test_target",
            "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
            "structure": {"artifact_ref": "prepared-target.cif", "format": "mmcif", "sha256": prep_cif["sha256"]},
            "numbering": [],
            "hotspot_residues": [{"chain": "A", "number": 10, "scheme": "author", "expected_residue": "ALA"}],
            "forbidden_residues": [{"chain": "A", "number": 160, "scheme": "author", "expected_residue": "SER"}],
            "forbidden_clearance_angstrom": 4.0,
            "design_constraints": {"chemistry": "head_to_tail_amide", "length_range": {"min": 8, "max": 16}},
        }
        ts_art = self.write_artifact(
            run_id, rel_path="files/target-spec.json", content=json.dumps(target_spec_doc, indent=2),
            kind="gx_target_spec", job_id=jid_prep,
        )
        xw_art = self.write_artifact(
            run_id, rel_path="files/residue-crosswalk.json", content=json.dumps({"target_id": "test_target"}),
            kind="json_report", job_id=jid_prep,
        )
        self.add_job_with_manifest(
            run_id,
            job_id=jid_prep,
            capability_id="macrocycle-target-prep",
            capability_version=version,
            status="SUCCEEDED",
            inputs=[{"role": "structure", **in_target}],
            output_declarations=[
                {"name": "target-spec.json", "kind": "file:gx_target_spec", "required": True, "nature": "analysis"},
                {"name": "prepared-target.cif", "kind": "file:mmcif_structure", "required": True, "nature": "analysis"},
                {"name": "residue-crosswalk.json", "kind": "file:json_report", "required": True, "nature": "analysis"},
            ],
            outputs=[ts_art, prep_cif, xw_art],
            include_bvv=include_bvv,
            branch_version_verification=bvv_value,
        )

        # Stage 1: macrocycle-boltzgen-generate
        jid_gen = self._next_id("gxj_gen")
        gen_cif_text = _make_complex_mmcif(
            binder_seq,
            closure_bond_A=stage1_bond,
            include_struct_conn=True,
            forbidden_dist_A=stage1_forb_dist,
            hotspot_dist_A=3.2,
        )
        gen_struct_art = self.write_artifact(
            run_id, rel_path="files/structures/boltzgen-000.cif", content=gen_cif_text,
            kind="mmcif_structure", job_id=jid_gen,
        )
        top_art = self.write_artifact(
            run_id, rel_path="files/top-candidate.cif", content=gen_cif_text,
            kind="mmcif_structure", job_id=jid_gen,
        )
        gen_log_art = self.write_artifact(
            run_id, rel_path="files/upstream-run.log", content="# boltzgen ok\n",
            kind="upstream_log", job_id=jid_gen,
        )
        ckey = auditor.canonical_entity_key_for(binder_seq, "head_to_tail_amide")
        gen_bond_ok = 1.28 <= stage1_bond <= 1.38
        gen_cand: dict[str, Any] = {
            "candidate_id": "boltzgen-000",
            "chemistry": "head_to_tail_amide",
            "sequence": binder_seq,
            "length": len(binder_seq),
            "canonical_entity_key": ckey,
            "closure": {
                "declared_connections": 1,
                "bond_length_in_range": gen_bond_ok,
                "bond_length_angstrom": stage1_bond,
                "accepted_range_angstrom": [1.28, 1.38],
            },
            "structure": {"artifact_ref": "structures/boltzgen-000.cif", "format": "mmcif", "sha256": gen_struct_art["sha256"]},
            "scores": [],
            "filters": [],
        }
        if is_v2:
            gen_cand["raw_measurements"] = {
                "closure_bond_angstrom": stage1_bond,
                "min_forbidden_clearance_angstrom": stage1_forb_dist,
            }
            gen_cand["topology_evidence"] = _make_topology_evidence(stage1_bond, True, binder_seq)
        gen_cohort_doc = {
            "schema": cohort_schema,
            "cohort_id": f"boltzgen-{run_id}",
            "target_id": "test_target",
            "produced_by": {"capability": f"macrocycle-boltzgen-generate@{version}"},
            "candidates": [gen_cand],
            "denominators": {
                "generated": 1,
                "distinct_entities": 1,
                "evaluated": 1,
                "passed": 1 if gen_bond_ok else 0,
                "stage_counts": [{"stage": "generation", "entered": 1, "survived": 1}],
            },
        }
        gen_cohort_art = self.write_artifact(
            run_id, rel_path="files/candidate-cohort.json", content=json.dumps(gen_cohort_doc, indent=2),
            kind="gx_candidate_cohort", job_id=jid_gen,
        )
        self.add_job_with_manifest(
            run_id,
            job_id=jid_gen,
            capability_id="macrocycle-boltzgen-generate",
            capability_version=version,
            status="SUCCEEDED",
            inputs=[{"role": "structure", **prep_cif}, {"role": "target_spec", **ts_art}],
            output_declarations=[
                {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "model_prediction"},
                {"name": "top-candidate.cif", "kind": "file:mmcif_structure", "required": False, "nature": "model_prediction"},
                {"name": "structures", "kind": "dir:mmcif_structure", "required": False, "nature": "model_prediction"},
                {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True, "nature": "observed"},
            ],
            outputs=[gen_cohort_art, top_art, gen_struct_art, gen_log_art],
            include_bvv=include_bvv,
            branch_version_verification=bvv_value,
        )

        # Stage 2: macrocycle-stage1-filter
        jid_s1 = self._next_id("gxj_s1")
        s1_bond_ok = 1.28 <= stage1_bond <= 1.38
        s1_forb_ok = stage1_forb_dist >= 4.0
        s1_raw_pass = s1_bond_ok and s1_forb_ok and (not stage1_reject)
        s1_reported_pass = True if stage1_dishonest_pass else s1_raw_pass

        s1_outputs: list[dict[str, Any]] = []
        s1_pass_cif = None
        if s1_reported_pass:
            s1_pass_cif = self.write_artifact(
                run_id, rel_path="files/passing-candidate.cif", content=gen_cif_text,
                kind="mmcif_structure", job_id=jid_s1,
            )
            s1_outputs.append(s1_pass_cif)

        s1_reasons: list[str] = []
        if not s1_bond_ok:
            s1_reasons.append("closure_bond_out_of_range")
        if not s1_forb_ok:
            s1_reasons.append("forbidden_clearance_below_4A")
        if stage1_reject and not s1_reasons:
            s1_reasons.append("rejected")

        s1_cand: dict[str, Any] = {
            "candidate_id": "stage1-000",
            "chemistry": "head_to_tail_amide",
            "sequence": binder_seq,
            "length": len(binder_seq),
            "canonical_entity_key": ckey,
            "closure": {
                "declared_connections": 1,
                "bond_length_in_range": True if stage1_dishonest_pass else s1_bond_ok,
                "bond_length_angstrom": round(stage1_bond, 4) if stage1_dishonest_pass else stage1_bond,
                "accepted_range_angstrom": [1.28, 1.38],
            },
            "structure": {
                "artifact_ref": "passing-candidate.cif" if s1_reported_pass else "boltzgen-000.cif",
                "format": "mmcif",
                "sha256": s1_pass_cif["sha256"] if s1_pass_cif else gen_struct_art["sha256"],
            },
            "scores": [
                {"metric": "min_forbidden_clearance_angstrom", "value": round(stage1_forb_dist, 4) if stage1_dishonest_pass else stage1_forb_dist}
            ],
            "filters": [
                {"filter": "struct_conn_declared", "passed": True},
                {"filter": "closure_bond_length", "passed": True if stage1_dishonest_pass else s1_bond_ok},
                {"filter": "intra_ring_steric_clash", "passed": True},
                {"filter": "forbidden_region_clearance", "passed": True if stage1_dishonest_pass else s1_forb_ok},
            ],
        }
        if is_v2:
            s1_cand["raw_measurements"] = {
                "closure_bond_angstrom": stage1_bond,
                "min_forbidden_clearance_angstrom": stage1_forb_dist,
            }
            s1_cand["topology_evidence"] = _make_topology_evidence(stage1_bond, True, binder_seq)
            s1_cand["geometry_verdict"] = "PASS" if (stage1_dishonest_pass or s1_bond_ok) else "REJECTED"
            s1_cand["site_contact_verdict"] = "PASS" if (stage1_dishonest_pass or s1_forb_ok) else "REJECTED"
            s1_cand["overall_verdict"] = "PASS" if s1_reported_pass else "REJECTED"
            s1_cand["passed_all"] = s1_reported_pass
            s1_cand["rejection_reasons"] = [] if s1_reported_pass else s1_reasons

        s1_cohort_doc = {
            "schema": cohort_schema,
            "cohort_id": f"stage1-{run_id}",
            "target_id": "test_target",
            "produced_by": {"capability": f"macrocycle-stage1-filter@{version}"},
            "candidates": [s1_cand],
            "denominators": {
                "generated": 1,
                "distinct_entities": 1,
                "evaluated": 1,
                "passed": 1 if s1_reported_pass else 0,
                "stage_counts": [{"stage": "biophysical_filter", "entered": 1, "survived": 1 if s1_reported_pass else 0}],
            },
        }
        s1_cohort_art = self.write_artifact(
            run_id, rel_path="files/candidate-cohort.json", content=json.dumps(s1_cohort_doc, indent=2),
            kind="gx_candidate_cohort", job_id=jid_s1,
        )
        s1_qc_doc: dict[str, Any] = {
            "schema": "gx.macrocycle-stage1-qc/1",
            "input_sha256": gen_struct_art["sha256"],
            "passed": s1_reported_pass,
        }
        if is_v2:
            s1_qc_doc["raw_measurements"] = s1_cand["raw_measurements"]
            s1_qc_doc["overall_verdict"] = s1_cand["overall_verdict"]
            s1_qc_doc["passed_all"] = s1_reported_pass
            s1_qc_doc["rejection_reasons"] = s1_cand["rejection_reasons"]
        s1_qc_art = self.write_artifact(
            run_id, rel_path="files/stage1-qc.json", content=json.dumps(s1_qc_doc, indent=2),
            kind="json_report", job_id=jid_s1,
        )
        s1_outputs.extend([s1_cohort_art, s1_qc_art])
        self.add_job_with_manifest(
            run_id,
            job_id=jid_s1,
            capability_id="macrocycle-stage1-filter",
            capability_version=version,
            status="SUCCEEDED",
            inputs=[{"role": "structure", **gen_struct_art}, {"role": "target_spec", **ts_art}],
            output_declarations=[
                {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "analysis"},
                {"name": "passing-candidate.cif", "kind": "file:mmcif_structure", "required": False, "nature": "analysis"},
                {"name": "stage1-qc.json", "kind": "file:json_report", "required": True, "nature": "analysis"},
            ],
            outputs=s1_outputs,
            parameters={"bond_min_angstrom": 1.28, "bond_max_angstrom": 1.38, "forbidden_clearance_angstrom": 4.0},
            include_bvv=include_bvv,
            branch_version_verification=bvv_value,
        )

        # Stage 3: macrocycle-boltz2-cofold-eval (when requested and Stage-1 passed)
        jid_s2 = None
        s2_cif_art = None
        s2_cohort_art = None
        if include_stage2 and s1_pass_cif is not None:
            jid_s2 = self._next_id("gxj_s2")
            s2_bond_ok = 1.28 <= stage2_bond <= 1.38
            # Keep target A:160 fixed at stage1_forb_dist; shift binder along Z so post-refold clearance == stage2_forb_dist!
            eff_shift = stage2_shift
            if eff_shift == (0.0, 0.0, 0.0) and abs(stage2_forb_dist - stage1_forb_dist) > 1e-9:
                eff_shift = (0.0, 0.0, stage2_forb_dist - stage1_forb_dist)
            s2_cif_text = _make_complex_mmcif(
                binder_seq,
                closure_bond_A=stage2_bond,
                include_struct_conn=s2_bond_ok,
                forbidden_dist_A=stage1_forb_dist,
                hotspot_dist_A=3.2,
                binder_shift=eff_shift,
            )
            s2_cif_art = self.write_artifact(
                run_id, rel_path="files/refolded-complex.cif", content=s2_cif_text,
                kind="mmcif_structure", job_id=jid_s2,
            )
            s2_log_art = self.write_artifact(
                run_id, rel_path="files/upstream-run.log", content="# boltz2 ok\n",
                kind="upstream_log", job_id=jid_s2,
            )
            # Compute actual post-refold forbidden distance from the rigid target + shifted binder
            s2_chains_tmp, _ = auditor.parse_mmcif(s2_cif_art["path"])
            b_pts_tmp = [pt for r in s2_chains_tmp["B"] for pt in r["heavy"]]
            forb_res_tmp = next(r for r in s2_chains_tmp["A"] if r["auth_seq_id"] == 160)
            actual_s2_forb = auditor.min_dist_pts_raw(b_pts_tmp, forb_res_tmp["heavy"])
            assert actual_s2_forb is not None
            s2_forb_ok = actual_s2_forb >= 4.0
            pose_rmsd = math.sqrt(sum(x * x for x in eff_shift))
            max_pose_rmsd = 5.0
            s2_pose_ok = pose_rmsd <= max_pose_rmsd
            s2_pass = s2_bond_ok and s2_forb_ok and s2_pose_ok and (not stage2_reject)
            s2_reasons: list[str] = []
            if not s2_bond_ok:
                s2_reasons.append("post_refold_unclosed")
            if not s2_forb_ok:
                s2_reasons.append("post_refold_forbidden_clash")
            if not s2_pose_ok:
                s2_reasons.append("pose_drift_exceeds_max_pose_rmsd")
            if stage2_reject and not s2_reasons:
                s2_reasons.append("stage2_rejected")

            s2_cand: dict[str, Any] = {
                "candidate_id": "boltz2-000",
                "chemistry": "head_to_tail_amide",
                "sequence": binder_seq,
                "length": len(binder_seq),
                "canonical_entity_key": ckey,
                "closure": {
                    "declared_connections": 1 if s2_bond_ok else 0,
                    "bond_length_in_range": s2_bond_ok,
                    "bond_length_angstrom": stage2_bond,
                    "accepted_range_angstrom": [1.28, 1.38],
                },
                "structure": {"artifact_ref": "refolded-complex.cif", "format": "mmcif", "sha256": s2_cif_art["sha256"]},
                "scores": [
                    {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": actual_s2_forb},
                    {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd},
                ],
                "filters": [
                    {"filter": "post_refold_closure", "passed": s2_bond_ok},
                    {"filter": "post_refold_forbidden_clearance", "passed": s2_forb_ok},
                ],
            }
            if is_v2:
                s2_cand["raw_measurements"] = {
                    "post_refold_closure_bond_angstrom": stage2_bond,
                    "post_refold_min_forbidden_clearance_angstrom": actual_s2_forb,
                    "complex_binder_pose_rmsd_angstrom": pose_rmsd,
                }
                s2_cand["topology_evidence"] = _make_topology_evidence(stage2_bond, s2_bond_ok, binder_seq)
                s2_cand["geometry_verdict"] = "PASS" if s2_bond_ok else "REJECTED"
                s2_cand["site_contact_verdict"] = "PASS" if s2_forb_ok else "REJECTED"
                s2_cand["pose_preservation_verdict"] = "PASS" if s2_pose_ok else "REJECTED"
                s2_cand["overall_verdict"] = "PROMOTABLE" if s2_pass else "REJECTED"
                s2_cand["passed_all"] = s2_pass
                s2_cand["rejection_reasons"] = [] if s2_pass else s2_reasons

            s2_cohort_doc = {
                "schema": cohort_schema,
                "cohort_id": f"boltz2-{run_id}",
                "target_id": "test_target",
                "produced_by": {"capability": f"macrocycle-boltz2-cofold-eval@{version}"},
                "candidates": [s2_cand],
                "denominators": {
                    "generated": 1,
                    "distinct_entities": 1,
                    "evaluated": 1,
                    "passed": 1 if s2_pass else 0,
                    "stage_counts": [{"stage": "interface_evaluation", "entered": 1, "survived": 1 if s2_pass else 0}],
                },
            }
            s2_cohort_art = self.write_artifact(
                run_id, rel_path="files/candidate-cohort.json", content=json.dumps(s2_cohort_doc, indent=2),
                kind="gx_candidate_cohort", job_id=jid_s2,
            )
            s2_metrics_doc: dict[str, Any] = {
                "schema": "gx.macrocycle-cofold-eval/1",
                "post_refold_closure_bond_angstrom": stage2_bond,
                "post_refold_min_forbidden_clearance_angstrom": actual_s2_forb,
                "complex_binder_pose_rmsd_angstrom": pose_rmsd,
                "refolded_complex_sha256": s2_cif_art["sha256"],
            }
            if is_v2:
                s2_metrics_doc["raw_measurements"] = s2_cand["raw_measurements"]
                s2_metrics_doc["overall_verdict"] = s2_cand["overall_verdict"]
                s2_metrics_doc["passed_all"] = s2_pass
            s2_metrics_art = self.write_artifact(
                run_id, rel_path="files/interface-metrics.json", content=json.dumps(s2_metrics_doc, indent=2),
                kind="json_report", job_id=jid_s2,
            )
            self.add_job_with_manifest(
                run_id,
                job_id=jid_s2,
                capability_id="macrocycle-boltz2-cofold-eval",
                capability_version=version,
                status="SUCCEEDED",
                inputs=[{"role": "structure", **s1_pass_cif}, {"role": "target_spec", **ts_art}],
                output_declarations=[
                    {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "model_prediction"},
                    {"name": "refolded-complex.cif", "kind": "file:mmcif_structure", "required": True, "nature": "model_prediction"},
                    {"name": "interface-metrics.json", "kind": "file:json_report", "required": True, "nature": "model_prediction"},
                    {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True, "nature": "observed"},
                ],
                outputs=[s2_cohort_art, s2_cif_art, s2_metrics_art, s2_log_art],
                parameters={"forbidden_clearance_angstrom": 4.0, "hotspot_contact_cutoff": 4.0, "max_pose_rmsd": max_pose_rmsd},
                include_bvv=include_bvv,
                branch_version_verification=bvv_value,
            )

        self.conn.commit()
        return {
            "run_id": run_id,
            "jid_prep": jid_prep,
            "jid_gen": jid_gen,
            "jid_s1": jid_s1,
            "jid_s2": jid_s2,
            "ts_art": ts_art,
            "prep_cif": prep_cif,
            "gen_struct_art": gen_struct_art,
            "s1_qc_art": s1_qc_art,
            "s1_pass_cif": s1_pass_cif,
            "s1_cohort_art": s1_cohort_art,
            "s2_cif_art": s2_cif_art,
            "s2_cohort_art": s2_cohort_art,
            "lead_thread": lead_thread,
            "lead_turn": lead_turn,
            "lead_rollout": lead_rollout,
            "sub_rollout": sub_rollout,
        }


class Gate11AuditorRepairV2Tests(unittest.TestCase):
    # ------------------------------------------------------------------- AST pure-stdlib check
    def test_ast_pure_stdlib_zero_gx_core_or_plugin_imports(self) -> None:
        source = AUDITOR_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(AUDITOR_PATH))
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    imported.add(top)
                    self.assertNotIn("gx_core", alias.name)
                    self.assertNotIn("plugins", alias.name)
                    self.assertIn(top, stdlib, f"Non-stdlib import {alias.name!r} forbidden in Gate 11 auditor")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "Relative imports are forbidden in Gate 11 auditor")
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                imported.add(top)
                self.assertNotIn("gx_core", mod)
                self.assertNotIn("plugins", mod)
                self.assertIn(top, stdlib, f"Non-stdlib import from {mod!r} forbidden in Gate 11 auditor")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "__import__":
                    self.fail("Dynamic __import__ forbidden in Gate 11 auditor")
        self.assertNotIn("importlib", imported)
        self.assertNotIn("numpy", imported)

    # ------------------------------------------------------------------- Baseline strict v2 PASS
    def test_baseline_complete_v2_run_passes_strict_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_v2_baseline")
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Unexpected errors: {res['errors']}")
            self.assertEqual(res["strict_v2_verdict"], "PASS")
            self.assertEqual(res["historical_verdict"], "PASS")
            self.assertEqual(res["reconciliation_ledger"]["counts"]["missing"], 0)
            self.assertEqual(res["reconciliation_ledger"]["counts"]["mismatched"], 0)
            self.assertEqual(res["reconciliation_ledger"]["counts"]["unexpected"], 0)
            self.assertEqual(res["reconciliation_ledger"]["counts"]["duplicate"], 0)
            self.assertGreater(res["reconciliation_ledger"]["counts"]["expected"], 0)
            self.assertEqual(res["candidate_summary"]["promotable"], 1)

            # CLI smoke check
            out_json = Path(tmp) / "audit.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(AUDITOR_PATH),
                    "--state", str(state),
                    "--run-id", info["run_id"],
                    "--require-complete", "--require-v2",
                    "--out", str(out_json),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            loaded = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(loaded["passed"])

    # ------------------------------------------------------------------- Negative Injection 1: Delete 1 artifact on disk
    def test_negative_1_delete_required_artifact_file_on_disk_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg1")
            finally:
                fb.close()
            info["s1_qc_art"]["path"].unlink()
            res = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res["passed"])
            self.assertEqual(res["strict_v2_verdict"], "FAIL")
            self.assertGreaterEqual(res["artifacts_reconciliation"]["counts"]["missing"], 1)
            self.assertGreaterEqual(res["checks"]["artifact_sha256"]["missing_on_disk"], 1)

    # ------------------------------------------------------------------- Negative Injection 2: Simultaneous file + DB delete (Red Light 3b)
    def test_negative_2_simultaneous_file_and_db_row_deletion_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg2")
                # Delete BOTH the disk file AND the artifacts table row!
                info["s1_qc_art"]["path"].unlink()
                fb.conn.execute("DELETE FROM artifacts WHERE artifact_ref=?", (info["s1_qc_art"]["artifact_ref"],))
                fb.conn.commit()
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res["passed"])
            self.assertEqual(res["strict_v2_verdict"], "FAIL")
            missing_keys = [m["identity_key"] for m in res["artifacts_reconciliation"]["missing"]]
            self.assertIn(f"job:{info['jid_s1']}:stage1-qc.json", missing_keys)

            # Even harsher: ALSO wipe stage1-qc.json from outcome_json & completion_json;
            # admission_json.output_declarations STILL catches it!
            conn = sqlite3.connect(state / "gx.db")
            try:
                jrow = conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (info["jid_s1"],)).fetchone()
                out_doc = json.loads(jrow[0])
                out_doc["outputs"] = [o for o in out_doc["outputs"] if o["output_name"] != "stage1-qc.json"]
                conn.execute("UPDATE jobs SET outcome_json=? WHERE job_id=?", (_canonical_json(out_doc), info["jid_s1"]))
                mrow = conn.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?", (info["jid_s1"],)).fetchone()
                c_doc = json.loads(mrow[0])
                c_doc["outputs"] = [o for o in c_doc["outputs"] if o["output_name"] != "stage1-qc.json"]
                conn.execute("UPDATE p0_execution_manifests SET completion_json=? WHERE job_id=?", (_canonical_json(c_doc), info["jid_s1"]))
                conn.commit()
            finally:
                conn.close()
            res2 = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res2["passed"])
            missing_keys2 = [m["identity_key"] for m in res2["artifacts_reconciliation"]["missing"]]
            self.assertIn(f"job:{info['jid_s1']}:stage1-qc.json", missing_keys2)

    # ------------------------------------------------------------------- Negative Injection 3: Count-preserving identity swap
    def test_negative_3_count_preserving_identity_swap_fails(self) -> None:
        # 3a: Swap candidate CIF content + update DB/outcome SHA while cohort declares original identity
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg3a", binder_seq="TVTVNGVTVRTPTG")
                swapped_cif = _make_complex_mmcif("ACDEFGHIKLMNPQ", closure_bond_A=1.33, forbidden_dist_A=12.0)
                p = info["s1_pass_cif"]["path"]
                p.write_text(swapped_cif, encoding="utf-8")
                new_sha = _sha256_file(p)
                # Tamperer even rewrites artifacts.sha256 + outcome_json + completion_json!
                fb.conn.execute("UPDATE artifacts SET sha256=?, bytes=? WHERE artifact_ref=?", (new_sha, p.stat().st_size, info["s1_pass_cif"]["artifact_ref"]))
                for tbl, col in (("jobs", "outcome_json"), ("p0_execution_manifests", "completion_json")):
                    doc = json.loads(fb.conn.execute(f"SELECT {col} FROM {tbl} WHERE job_id=?", (info["jid_s1"],)).fetchone()[0])
                    for o in doc["outputs"]:
                        if o["output_name"] == "passing-candidate.cif":
                            o["sha256"] = new_sha
                            o["runner_sha256"] = new_sha
                    fb.conn.execute(f"UPDATE {tbl} SET {col}=? WHERE job_id=?", (_canonical_json(doc), info["jid_s1"]))
                fb.conn.commit()
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res["passed"])
            self.assertEqual(res["strict_v2_verdict"], "FAIL")
            self.assertGreaterEqual(res["artifacts_reconciliation"]["counts"]["mismatched"], 1)

        # 3b: Delete 1 required artifact (file+DB) AND insert 1 spurious undeclared artifact (same count!)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg3b")
                info["s1_qc_art"]["path"].unlink()
                fb.conn.execute("DELETE FROM artifacts WHERE artifact_ref=?", (info["s1_qc_art"]["artifact_ref"],))
                fb.write_artifact(
                    "gxr_neg3b",
                    rel_path="files/fake-replacement.json",
                    content=json.dumps({"fake": True}),
                    kind="json_report",
                    job_id=info["jid_s1"],
                )
                fb.conn.commit()
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res["passed"])
            self.assertGreaterEqual(res["artifacts_reconciliation"]["counts"]["missing"], 1)
            self.assertGreaterEqual(res["artifacts_reconciliation"]["counts"]["unexpected"], 1)

    # ------------------------------------------------------------------- Negative Injection 4: Cross-run fill-in
    def test_negative_4_cross_run_fill_in_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                # Run A passes Stage-1 but is MISSING Stage-2!
                fb.build_complete_run("gxr_run_A", include_stage2=False)
                # Run B in the SAME DB completes ALL 4 stages including Stage-2!
                fb.build_complete_run("gxr_run_B", include_stage2=True)
            finally:
                fb.close()

            # Auditing Run A MUST FAIL (Run B's Stage-2 cannot satisfy Run A!)
            res_a = auditor.audit_state(state, run_id="gxr_run_A", require_complete=True)
            self.assertFalse(res_a["passed"])
            self.assertEqual(res_a["strict_v2_verdict"], "FAIL")
            missing_obs = [m["identity_key"] for m in res_a["obligations_reconciliation"]["missing"]]
            self.assertIn("stage:macrocycle-boltz2-cofold-eval", missing_obs)

            # Auditing Run B explicitly MUST PASS
            res_b = auditor.audit_state(state, run_id="gxr_run_B", require_complete=True, require_v2=True)
            self.assertTrue(res_b["passed"], f"Run B unexpected errors: {res_b['errors']}")
            self.assertEqual(res_b["strict_v2_verdict"], "PASS")

            # Omitting --run-id on a multi-run DB in strict mode MUST fail loudly!
            res_ambig = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res_ambig["passed"])
            self.assertTrue(any("Multiple runs found" in e for e in res_ambig["errors"]))

    # ------------------------------------------------------------------- Negative Injection 5: Missing rollout receipt (Red Light 3c)
    def test_negative_5_missing_on_disk_rollout_receipt_fails_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg5", write_rollouts=True)
            finally:
                fb.close()
            # Delete on-disk rollout while leaving SQLite p0_root_turn_usage intact (sqlite_verified would be True!)
            info["lead_rollout"].unlink()
            res = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res["passed"])
            self.assertEqual(res["strict_v2_verdict"], "FAIL")
            self.assertGreaterEqual(res["turns_reconciliation"]["counts"]["missing"], 1)

        # Also test rollout present on disk but missing turn_complete receipt -> mismatched -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_neg5b", write_rollouts=True)
                fb.write_rollout(
                    "gxr_neg5b",
                    thread_id=info["lead_thread"],
                    turn_id=info["lead_turn"],
                    provider="kimi",
                    model="k3.1-pro",
                    include_completion=False,
                    include_response=True,
                )
                fb.conn.commit()
            finally:
                fb.close()
            res2 = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res2["passed"])
            self.assertGreaterEqual(res2["turns_reconciliation"]["counts"]["mismatched"], 1)

    # ------------------------------------------------------------------- Negative Injection 6: Empty 0==0 Run (Red Light 3a)
    def test_negative_6_empty_zero_equals_zero_run_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.conn.execute(
                    "INSERT INTO runs(run_id,project_ref,objective,status,inputs_json,host_json,created_at,updated_at) "
                    "VALUES('gxr_empty','proj','Empty run','COMPLETED','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')"
                )
                fb.conn.execute(
                    "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,status) VALUES('gxr_empty','Empty',1,'[]','CLOSED')"
                )
                fb.conn.commit()
            finally:
                fb.close()

            # Must FAIL in strict mode EVEN with require_complete=False!
            res = auditor.audit_state(state, require_complete=False)
            self.assertFalse(res["passed"])
            self.assertEqual(res["strict_v2_verdict"], "FAIL")
            self.assertEqual(res["artifacts_reconciliation"]["counts"]["expected"], 0)
            self.assertGreaterEqual(res["obligations_reconciliation"]["counts"]["missing"], 1)

            res_c = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res_c["passed"])

    # ------------------------------------------------------------------- Positive Test 7: Complete Scientific Negative Studies
    def test_positive_7_complete_scientific_negative_studies_pass_strict(self) -> None:
        # 7a: Stage-2 negative study (Stage-1 passed, Stage-2 legitimately REJECTED on forbidden clearance & pose drift)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run(
                    "gxr_neg_study_s2",
                    stage2_reject=True,
                    stage2_forb_dist=2.5861,
                    goal_status="CLOSED",
                )
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Stage-2 negative study should PASS strict audit, got errors: {res['errors']}")
            self.assertEqual(res["strict_v2_verdict"], "PASS")
            self.assertEqual(res["candidate_summary"]["rejected"], 1)
            self.assertEqual(res["candidate_summary"]["promotable"], 0)

        # 7b: Stage-1 negative study (ALL Stage-1 candidates legitimately REJECTED on raw unrounded 3.99996 < 4.0!)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run(
                    "gxr_neg_study_s1",
                    include_stage2=False,
                    stage1_reject=True,
                    stage1_forb_dist=3.99996,
                    goal_status="CLOSED",
                )
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Stage-1 negative study should PASS strict audit, got errors: {res['errors']}")
            self.assertEqual(res["strict_v2_verdict"], "PASS")
            self.assertEqual(res["candidate_summary"]["rejected"], 1)
            self.assertEqual(res["candidate_summary"]["promotable"], 0)

    # ------------------------------------------------------------------- Positive Test 8: Zero Subagents & Delegated Subagents
    def test_positive_8_zero_delegated_subagents_passes_and_delegated_subagent_verified(self) -> None:
        # 8a: 0 subagents delegated -> 100% legal PASS
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run("gxr_zero_sub", subagent_id=None)
            finally:
                fb.close()
            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Zero-subagent run failed: {res['errors']}")
            self.assertEqual(res["checks"]["turn_verification"]["expected_subagents"], 0)
            self.assertEqual(res["checks"]["turn_verification"]["subagent_status"], "NONE_DELEGATED_OK")

        # 8b: 1 delegated subagent with metadata_verified=1 & valid child rollout -> PASS;
        # deleting child rollout -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                info = fb.build_complete_run("gxr_one_sub", subagent_id="thr_child_01", subagent_verified=1)
            finally:
                fb.close()
            res_ok = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res_ok["passed"], f"Verified subagent run failed: {res_ok['errors']}")
            self.assertEqual(res_ok["checks"]["turn_verification"]["expected_subagents"], 1)
            self.assertEqual(res_ok["checks"]["turn_verification"]["verified_subagents"], 1)

            info["sub_rollout"].unlink()
            res_bad = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertFalse(res_bad["passed"])
            self.assertGreaterEqual(res_bad["subagents_reconciliation"]["counts"]["missing"], 1)

    # ------------------------------------------------------------------- Positive Test 9: Retry Dedup + Full Classification + Raw-Float Boundaries + BVV + Sanitization
    def test_positive_9_retry_dedup_full_classification_and_raw_float_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                # Start with Candidate A passing all stages (Stage-2 attempt 1)
                seq_a = "TVTVNGVTVRTPTG"
                seq_a_rot = "GTVTVNGVTVRTPT"  # Cyclic rotation of seq_a -> SAME Duval key!
                seq_b = "NIETGEVDEVTGEG"  # Rejected in Stage-1 (bond=1.38004 > 1.38)
                seq_c = "KVNGKWVEINGTIV"  # INSUFFICIENT_EVIDENCE in Stage-1
                seq_d = "ETFDAKGNVDFTNG"  # Generated closed, unselected
                seq_e = "TGWVRVGDRLVKTP"  # Planned in v6_nodes (PENDING), unexecuted

                info = fb.build_complete_run("gxr_cls", binder_seq=seq_a)
                ts_art = info["ts_art"]
                prep_cif = info["prep_cif"]

                # Add a second BoltzGen batch generating B, C, D, E
                jid_gen2 = "gxj_gen_extra"
                extra_cands = []
                extra_arts = []
                cif_by_seq: dict[str, dict[str, Any]] = {}
                for idx, (sq, bnd, fdist) in enumerate((
                    (seq_b, 1.38004, 12.0),
                    (seq_c, 1.33, 12.0),
                    (seq_d, 1.33, 12.0),
                    (seq_e, 1.33, 12.0),
                )):
                    ctext = _make_complex_mmcif(sq, closure_bond_A=bnd, include_struct_conn=True, forbidden_dist_A=fdist)
                    cart = fb.write_artifact("gxr_cls", rel_path=f"files/structures/cand-{idx}.cif", content=ctext, kind="mmcif_structure", job_id=jid_gen2)
                    extra_arts.append(cart)
                    cif_by_seq[sq] = cart
                    bok = 1.28 <= bnd <= 1.38
                    extra_cands.append({
                        "candidate_id": f"gen2-{idx}",
                        "chemistry": "head_to_tail_amide",
                        "sequence": sq,
                        "length": len(sq),
                        "canonical_entity_key": auditor.canonical_entity_key_for(sq),
                        "closure": {"declared_connections": 1, "bond_length_in_range": bok, "bond_length_angstrom": bnd, "accepted_range_angstrom": [1.28, 1.38]},
                        "structure": {"artifact_ref": f"structures/cand-{idx}.cif", "format": "mmcif", "sha256": cart["sha256"]},
                        "raw_measurements": {"closure_bond_angstrom": bnd, "min_forbidden_clearance_angstrom": fdist},
                        "topology_evidence": _make_topology_evidence(bnd, True, sq),
                        "scores": [],
                        "filters": [],
                    })
                gen2_log = fb.write_artifact("gxr_cls", rel_path="files/upstream-run.log", content="# ok\n", kind="upstream_log", job_id=jid_gen2)
                gen2_coh = fb.write_artifact(
                    "gxr_cls",
                    rel_path="files/candidate-cohort.json",
                    content=json.dumps({
                        "schema": "gx.candidate_cohort/2",
                        "cohort_id": "gen2",
                        "target_id": "test_target",
                        "produced_by": {"capability": "macrocycle-boltzgen-generate@2"},
                        "candidates": extra_cands,
                        "denominators": {"generated": 4, "distinct_entities": 4, "evaluated": 4, "passed": 3, "stage_counts": []},
                    }),
                    kind="gx_candidate_cohort",
                    job_id=jid_gen2,
                )
                fb.add_job_with_manifest(
                    "gxr_cls", job_id=jid_gen2, capability_id="macrocycle-boltzgen-generate", capability_version="2",
                    status="SUCCEEDED", inputs=[{"role": "structure", **prep_cif}, {"role": "target_spec", **ts_art}],
                    output_declarations=[
                        {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "model_prediction"},
                        {"name": "structures", "kind": "dir:mmcif_structure", "required": False, "nature": "model_prediction"},
                        {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True, "nature": "observed"},
                    ],
                    outputs=[gen2_coh, gen2_log, *extra_arts],
                )

                # Stage-2 RETRY on Candidate A (using rotated sequence seq_a_rot -> same Duval canonical key!)
                jid_s2_retry = "gxj_s2_retry"
                s2_retry_cif_txt = _make_complex_mmcif(seq_a_rot, closure_bond_A=1.325, include_struct_conn=True, forbidden_dist_A=12.0)
                s2_retry_cif = fb.write_artifact("gxr_cls", rel_path="files/refolded-complex.cif", content=s2_retry_cif_txt, kind="mmcif_structure", job_id=jid_s2_retry)
                s2_retry_log = fb.write_artifact("gxr_cls", rel_path="files/upstream-run.log", content="# retry\n", kind="upstream_log", job_id=jid_s2_retry)
                s2_retry_coh = fb.write_artifact(
                    "gxr_cls", rel_path="files/candidate-cohort.json",
                    content=json.dumps({
                        "schema": "gx.candidate_cohort/2", "cohort_id": "s2-retry", "target_id": "test_target",
                        "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@2"},
                        "candidates": [{
                            "candidate_id": "boltz2-retry", "chemistry": "head_to_tail_amide",
                            "sequence": seq_a_rot, "length": len(seq_a_rot),
                            "canonical_entity_key": auditor.canonical_entity_key_for(seq_a_rot),
                            "closure": {"declared_connections": 1, "bond_length_in_range": True, "bond_length_angstrom": 1.325, "accepted_range_angstrom": [1.28, 1.38]},
                            "structure": {"artifact_ref": "refolded-complex.cif", "format": "mmcif", "sha256": s2_retry_cif["sha256"]},
                            "raw_measurements": {"post_refold_closure_bond_angstrom": 1.325, "post_refold_min_forbidden_clearance_angstrom": 12.0},
                            "topology_evidence": _make_topology_evidence(1.325, True, seq_a_rot),
                            "geometry_verdict": "PASS", "site_contact_verdict": "PASS", "pose_preservation_verdict": "PASS",
                            "overall_verdict": "PROMOTABLE", "passed_all": True, "rejection_reasons": [],
                            "scores": [], "filters": [{"filter": "post_refold_closure", "passed": True}, {"filter": "post_refold_forbidden_clearance", "passed": True}],
                        }],
                        "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1, "stage_counts": []},
                    }),
                    kind="gx_candidate_cohort", job_id=jid_s2_retry,
                )
                s2_retry_met = fb.write_artifact(
                    "gxr_cls", rel_path="files/interface-metrics.json",
                    content=json.dumps({"refolded_complex_sha256": s2_retry_cif["sha256"], "overall_verdict": "PROMOTABLE", "passed_all": True}),
                    kind="json_report", job_id=jid_s2_retry,
                )
                fb.add_job_with_manifest(
                    "gxr_cls", job_id=jid_s2_retry, capability_id="macrocycle-boltz2-cofold-eval", capability_version="2",
                    status="SUCCEEDED", inputs=[{"role": "structure", **info["s1_pass_cif"]}, {"role": "target_spec", **ts_art}],
                    output_declarations=[
                        {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "model_prediction"},
                        {"name": "refolded-complex.cif", "kind": "file:mmcif_structure", "required": True, "nature": "model_prediction"},
                        {"name": "interface-metrics.json", "kind": "file:json_report", "required": True, "nature": "model_prediction"},
                        {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True, "nature": "observed"},
                    ],
                    outputs=[s2_retry_coh, s2_retry_cif, s2_retry_met, s2_retry_log],
                )

                # Stage-1 REJECTED on Candidate B (raw bond 1.38004 > 1.38!)
                jid_s1_b = "gxj_s1_b"
                s1_b_coh = fb.write_artifact(
                    "gxr_cls", rel_path="files/candidate-cohort.json",
                    content=json.dumps({
                        "schema": "gx.candidate_cohort/2", "cohort_id": "s1-b", "target_id": "test_target",
                        "produced_by": {"capability": "macrocycle-stage1-filter@2"},
                        "candidates": [{
                            "candidate_id": "s1-b", "chemistry": "head_to_tail_amide",
                            "sequence": seq_b, "length": len(seq_b),
                            "canonical_entity_key": auditor.canonical_entity_key_for(seq_b),
                            "closure": {"declared_connections": 1, "bond_length_in_range": False, "bond_length_angstrom": 1.38004, "accepted_range_angstrom": [1.28, 1.38]},
                            "structure": {"artifact_ref": "cand-0.cif", "format": "mmcif", "sha256": cif_by_seq[seq_b]["sha256"]},
                            "raw_measurements": {"closure_bond_angstrom": 1.38004, "min_forbidden_clearance_angstrom": 12.0},
                            "topology_evidence": _make_topology_evidence(1.38004, True, seq_b),
                            "geometry_verdict": "REJECTED", "site_contact_verdict": "PASS",
                            "overall_verdict": "REJECTED", "passed_all": False, "rejection_reasons": ["closure_bond_gt_1.38"],
                            "scores": [], "filters": [{"filter": "closure_bond_length", "passed": False}, {"filter": "forbidden_region_clearance", "passed": True}],
                        }],
                        "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 0, "stage_counts": []},
                    }),
                    kind="gx_candidate_cohort", job_id=jid_s1_b,
                )
                s1_b_qc = fb.write_artifact(
                    "gxr_cls", rel_path="files/stage1-qc.json",
                    content=json.dumps({"input_sha256": cif_by_seq[seq_b]["sha256"], "passed": False, "passed_all": False, "overall_verdict": "REJECTED", "rejection_reasons": ["closure_bond_gt_1.38"]}),
                    kind="json_report", job_id=jid_s1_b,
                )
                fb.add_job_with_manifest(
                    "gxr_cls", job_id=jid_s1_b, capability_id="macrocycle-stage1-filter", capability_version="2",
                    status="SUCCEEDED", inputs=[{"role": "structure", **cif_by_seq[seq_b]}, {"role": "target_spec", **ts_art}],
                    output_declarations=[
                        {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "analysis"},
                        {"name": "stage1-qc.json", "kind": "file:json_report", "required": True, "nature": "analysis"},
                    ],
                    outputs=[s1_b_coh, s1_b_qc],
                )

                # Stage-1 INSUFFICIENT_EVIDENCE on Candidate C
                jid_s1_c = "gxj_s1_c"
                s1_c_coh = fb.write_artifact(
                    "gxr_cls", rel_path="files/candidate-cohort.json",
                    content=json.dumps({
                        "schema": "gx.candidate_cohort/2", "cohort_id": "s1-c", "target_id": "test_target",
                        "produced_by": {"capability": "macrocycle-stage1-filter@2"},
                        "candidates": [{
                            "candidate_id": "s1-c", "chemistry": "head_to_tail_amide",
                            "sequence": seq_c, "length": len(seq_c),
                            "canonical_entity_key": auditor.canonical_entity_key_for(seq_c),
                            "closure": {"declared_connections": 1, "bond_length_in_range": True, "bond_length_angstrom": 1.33, "accepted_range_angstrom": [1.28, 1.38]},
                            "structure": {"artifact_ref": "cand-1.cif", "format": "mmcif", "sha256": cif_by_seq[seq_c]["sha256"]},
                            "raw_measurements": {"closure_bond_angstrom": 1.33, "min_forbidden_clearance_angstrom": 12.0},
                            "topology_evidence": _make_topology_evidence(1.33, True, seq_c),
                            "geometry_verdict": "PASS", "site_contact_verdict": "INSUFFICIENT_EVIDENCE",
                            "overall_verdict": "INSUFFICIENT_EVIDENCE", "passed_all": False, "rejection_reasons": ["missing_reference_control"],
                            "scores": [], "filters": [{"filter": "closure_bond_length", "passed": True}, {"filter": "forbidden_region_clearance", "passed": True}],
                        }],
                        "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 0, "stage_counts": []},
                    }),
                    kind="gx_candidate_cohort", job_id=jid_s1_c,
                )
                s1_c_qc = fb.write_artifact(
                    "gxr_cls", rel_path="files/stage1-qc.json",
                    content=json.dumps({"input_sha256": cif_by_seq[seq_c]["sha256"], "passed": False, "passed_all": False, "overall_verdict": "INSUFFICIENT_EVIDENCE"}),
                    kind="json_report", job_id=jid_s1_c,
                )
                fb.add_job_with_manifest(
                    "gxr_cls", job_id=jid_s1_c, capability_id="macrocycle-stage1-filter", capability_version="2",
                    status="SUCCEEDED", inputs=[{"role": "structure", **cif_by_seq[seq_c]}, {"role": "target_spec", **ts_art}],
                    output_declarations=[
                        {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True, "nature": "analysis"},
                        {"name": "stage1-qc.json", "kind": "file:json_report", "required": True, "nature": "analysis"},
                    ],
                    outputs=[s1_c_coh, s1_c_qc],
                )

                # Candidate E: planned in v6_nodes (PENDING) without completed eval job -> unexecuted
                fb.conn.execute(
                    "INSERT INTO v6_nodes(node_id,run_id,branch_id,spec_json,status) VALUES('node_unexec','gxr_cls','br_gxr_cls',?,'PENDING')",
                    (_canonical_json({"capability": "macrocycle-stage1-filter@2", "inputs": {"structure": cif_by_seq[seq_e]["artifact_ref"]}}),),
                )
                fb.conn.commit()
            finally:
                fb.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Classification/retry run failed: {res['errors']}")
            cb = res["checks"]["candidate_breakdown"]
            # Stage-2 ran TWICE on the same Duval entity (seq_a and its cyclic rotation seq_a_rot)!
            self.assertEqual(cb["stage2_job_attempts"], 2)
            self.assertEqual(cb["unique_stage2_evaluated"], 1)
            self.assertEqual(cb["job_attempts"], 5)  # 3 stage1 + 2 stage2
            self.assertEqual(cb["unique_candidates"], 5)
            self.assertEqual(cb["counts"], {
                "divergent": 0,
                "promotable": 1,
                "rejected": 1,
                "insufficient_evidence": 1,
                "unselected": 1,
                "unexecuted": 1,
            })

        # Raw-float boundary anti-rounding test: 3.99996 < 4.0 dishonestly marked PASS -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run(
                    "gxr_boundary_forb",
                    stage1_forb_dist=3.99996,
                    stage1_dishonest_pass=True,
                )
            finally:
                fb.close()
            res_forb = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res_forb["passed"])

        # Raw-float boundary anti-rounding test: 1.38004 > 1.38 dishonestly marked PASS -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run(
                    "gxr_boundary_bond",
                    stage1_bond=1.38004,
                    stage1_dishonest_pass=True,
                )
            finally:
                fb.close()
            res_bond = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res_bond["passed"])

        # branch_version_verification failure -> strict FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            fb = CapstoneFixtureBuilder(state)
            try:
                fb.build_complete_run(
                    "gxr_bvv_fail",
                    include_bvv=True,
                    bvv_value={"verified": False, "status": "MISMATCH"},
                )
            finally:
                fb.close()
            res_bvv = auditor.audit_state(state, require_complete=True)
            self.assertFalse(res_bvv["passed"])
            self.assertTrue(any("branch_version_verification" in e for e in res_bvv["errors"]))

        # Sanitization check: never leak raw API keys or bearer tokens, while preserving 64-hex SHA-256!
        sample_sha = "a" * 64
        sanitized = auditor.sanitize_report({
            "sha256": sample_sha,
            "api_key": "sk-secret-key-9999999999999999",
            "note": "Authorization: Bearer supersecret_token_value_12345 and sk-abcdefghijklmnop",
        })
        self.assertEqual(sanitized["sha256"], sample_sha)
        self.assertEqual(sanitized["api_key"], "[REDACTED]")
        self.assertNotIn("supersecret", sanitized["note"])
        self.assertNotIn("sk-abcdefgh", sanitized["note"])

    # ------------------------------------------------------------------- Historical archive + cold-reopen check (+0 jobs, +0 turns)
    def test_historical_archive_and_cold_reopen_adds_zero_jobs_and_zero_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "hist_state"
            fb = CapstoneFixtureBuilder(state, include_v2_tables=False)
            try:
                fb.build_complete_run(
                    "gxr_hist_67df8b6",
                    version="1",
                    stage2_reject=True,
                    stage2_forb_dist=2.6724,
                    write_rollouts=False,  # Historical archive without external rollout sessions
                    include_bvv=False,
                    include_handoff_facts=False,
                    goal_status="CLOSED",
                )
            finally:
                fb.close()

            # Snapshot workspace state BEFORE audit (cold-reopen check)
            db_path = state / "gx.db"
            pre_db_sha = _sha256_file(db_path)
            pre_files = sorted(str(p.relative_to(state)) for p in state.rglob("*") if p.is_file())
            conn = sqlite3.connect(db_path)
            try:
                pre_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                pre_turns = conn.execute("SELECT COUNT(*) FROM p0_root_turn_usage").fetchone()[0]
            finally:
                conn.close()

            # 1) Historical mode: PASS historical_verdict, mark missing v2 items HISTORICAL_UNCOLLECTED, strict_v2_verdict == HISTORICAL_INCOMPLETE
            res_hist = auditor.audit_state(state, require_complete=True, historical=True)
            self.assertTrue(res_hist["passed"], f"Historical archive should pass historical mode: {res_hist['historical_errors']}")
            self.assertEqual(res_hist["historical_verdict"], "PASS")
            self.assertEqual(res_hist["strict_v2_verdict"], "HISTORICAL_INCOMPLETE")
            self.assertTrue(res_hist["is_historical_archive"])
            self.assertGreater(len(res_hist["recomputed_today"]), 0)
            uncollected_items = {u["item"]: u["status"] for u in res_hist["historical_uncollected"]}
            self.assertEqual(uncollected_items.get("p0_report_handoff_facts"), "HISTORICAL_UNCOLLECTED")
            self.assertEqual(uncollected_items.get("gx.candidate_cohort/2"), "HISTORICAL_UNCOLLECTED")
            self.assertEqual(uncollected_items.get("branch_version_verification"), "HISTORICAL_UNCOLLECTED")
            self.assertTrue(
                any(k.startswith("rollout:") and v == "HISTORICAL_UNCOLLECTED" for k, v in uncollected_items.items())
            )

            # 2) Strict mode on the same archive without rollouts MUST FAIL!
            res_strict = auditor.audit_state(state, require_complete=True, historical=False)
            self.assertFalse(res_strict["passed"])
            self.assertEqual(res_strict["strict_v2_verdict"], "FAIL")

            # 3) Cold-reopen invariant: +0 jobs, +0 model turns, DB untouched, zero files added!
            post_db_sha = _sha256_file(db_path)
            post_files = sorted(str(p.relative_to(state)) for p in state.rglob("*") if p.is_file())
            conn = sqlite3.connect(db_path)
            try:
                post_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                post_turns = conn.execute("SELECT COUNT(*) FROM p0_root_turn_usage").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(post_jobs - pre_jobs, 0)
            self.assertEqual(post_turns - pre_turns, 0)
            self.assertEqual(post_db_sha, pre_db_sha)
            self.assertEqual(post_files, pre_files)

    # ------------------------------------------------------------------- acceptance/run_suites.sh negative injection & multi-block sum
    def test_run_suites_sh_negative_injection_and_multiblock_aggregation(self) -> None:
        self.assertTrue(RUN_SUITES_PATH.is_file(), f"Missing {RUN_SUITES_PATH}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            (root / "acceptance" / "harness_final").mkdir(parents=True)
            (root / "acceptance" / "harness_refactor" / "integration").mkdir(parents=True)
            copied_sh = root / "acceptance" / "run_suites.sh"
            shutil.copyfile(RUN_SUITES_PATH, copied_sh)
            copied_sh.chmod(0o755)

            # Passing 2-block suite with 1 env-unexecuted skip (total: ran=5, passed=4, env_unexecuted=1, blocks=2)
            (root / "acceptance" / "harness_final" / "regressions.py").write_text(
                "import sys\n"
                "print('test_a ... ok')\n"
                "print('test_b ... ok')\n"
                "print('test_c ... ok')\n"
                "print('Ran 3 tests in 0.001s')\n"
                "print('')\n"
                "print('OK')\n"
                "print('test_d ... ok')\n"
                "print(\"test_e ... skipped 'GX_ASH_PROJ_ROOT mount unavailable'\")\n"
                "print('Ran 2 tests in 0.002s')\n"
                "print('')\n"
                "print('OK (skipped=1)')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            # Injected failing 2-block suite (Block 1: 4 ok; Block 2: 3 ran, failures=1, errors=1 -> total ran=7, passed=5, failed=1, errors=1, blocks=2)
            (root / "acceptance" / "harness_refactor" / "integration" / "regressions.py").write_text(
                "import sys\n"
                "print('Ran 4 tests in 0.001s')\n"
                "print('')\n"
                "print('OK')\n"
                "print('Ran 3 tests in 0.002s')\n"
                "print('')\n"
                "print('FAILED (failures=1, errors=1)')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )

            log_dir = Path(tmp) / "logs_fail"
            env = {**os.environ, "GX_RUN_SUITES_ORDER": "historical harness"}
            proc = subprocess.run(
                ["bash", str(copied_sh), str(log_dir)],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertNotEqual(proc.returncode, 0, "run_suites.sh MUST exit non-zero when any sub-suite fails")
            summary = json.loads((log_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAIL")
            self.assertEqual(summary["failed_suites"], ["harness"])
            self.assertEqual(summary["totals"]["ran"], 12)
            self.assertEqual(summary["totals"]["passed"], 9)
            self.assertEqual(summary["totals"]["failed"], 1)
            self.assertEqual(summary["totals"]["errors"], 1)
            self.assertEqual(summary["totals"]["env_unexecuted"], 1)
            self.assertEqual(summary["totals"]["skipped"], 0)
            by_suite = {s["suite"]: s for s in summary["suites"]}
            self.assertEqual(by_suite["historical"]["blocks"], 2)
            self.assertEqual(by_suite["historical"]["ran"], 5)
            self.assertEqual(by_suite["historical"]["passed"], 4)
            self.assertEqual(by_suite["historical"]["env_unexecuted"], 1)
            self.assertEqual(by_suite["harness"]["blocks"], 2)
            self.assertEqual(by_suite["harness"]["ran"], 7)
            self.assertEqual(by_suite["harness"]["passed"], 5)
            self.assertEqual(by_suite["harness"]["failed"], 1)
            self.assertEqual(by_suite["harness"]["errors"], 1)
            summary_txt = (log_dir / "summary.txt").read_text(encoding="utf-8")
            self.assertIn("harness", summary_txt)
            self.assertIn("status=FAIL", summary_txt)

            # Verify clean PASS when only passing sub-suite runs
            log_ok = Path(tmp) / "logs_ok"
            proc_ok = subprocess.run(
                ["bash", str(copied_sh), str(log_ok)],
                capture_output=True, text=True,
                env={**os.environ, "GX_RUN_SUITES_ORDER": "historical"},
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            summary_ok = json.loads((log_ok / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary_ok["status"], "PASS")
            self.assertEqual(summary_ok["failed_suites"], [])
            self.assertEqual(summary_ok["totals"]["ran"], 5)
            self.assertEqual(summary_ok["totals"]["passed"], 4)

    # ------------------------------------------------------------------- Exact Repair 1 & Repair 2 v2 schema interop
    def test_repair1_and_repair2_exact_schema_interoperability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_r12"
            fb = CapstoneFixtureBuilder(state, include_v2_tables=False)
            try:
                # Install exact Repair 1 tables from zzzzzzzzzzzz_repair_v2_handoffs.sql
                fb.conn.executescript(
                    """
                    CREATE TABLE p0_report_handoff_facts (
                        fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        report_ref TEXT NOT NULL,
                        module_instance_id TEXT NOT NULL,
                        fact_kind TEXT NOT NULL,
                        fact_key TEXT NOT NULL,
                        actor_kind TEXT NOT NULL,
                        actor_id TEXT,
                        pool_id TEXT,
                        thread_id TEXT,
                        turn_id TEXT,
                        task_id TEXT,
                        call_id TEXT,
                        decision_ref TEXT,
                        artifact_ref TEXT,
                        artifact_sha256 TEXT,
                        read_scope TEXT,
                        page_range_json TEXT,
                        action_kind TEXT,
                        action_ref TEXT,
                        detail_json TEXT,
                        at TEXT NOT NULL
                    );
                    CREATE TABLE p0_branch_adopted_versions (
                        run_id TEXT NOT NULL,
                        branch_id TEXT NOT NULL,
                        artifact_role TEXT NOT NULL,
                        artifact_ref TEXT NOT NULL,
                        artifact_sha256 TEXT NOT NULL,
                        decision_ref TEXT NOT NULL,
                        event_id INTEGER NOT NULL,
                        adopted_at TEXT NOT NULL,
                        PRIMARY KEY(run_id, branch_id, artifact_role)
                    );
                    """
                )
                info = fb.build_complete_run(
                    "gxr_r12",
                    version="2",
                    include_bvv=True,
                    bvv_value={
                        "status": "no_governing_adoption",
                        "branch_id": "run",
                        "governing_decision_ref": None,
                        "checked_roles": [{"role": "target_spec", "status": "no_governing_adoption"}],
                    },
                    include_handoff_facts=False,
                )
                # Populate exact Repair 1 4-fact handoff rows & branch adopted version
                rep_ref = fb.conn.execute(
                    "SELECT report_ref FROM p0_report_handoffs WHERE run_id='gxr_r12'"
                ).fetchone()[0]
                dec_ref = fb.conn.execute(
                    "SELECT decision_ref FROM v6_decisions WHERE run_id='gxr_r12'"
                ).fetchone()[0]
                for fkind in ("summary_delivered", "explicit_body_read", "decision_cited", "action_materialized"):
                    fb.conn.execute(
                        "INSERT INTO p0_report_handoff_facts("
                        "run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,"
                        "decision_ref,artifact_ref,artifact_sha256,action_kind,action_ref,at"
                        ") VALUES('gxr_r12',?,'mod_gxr_r12',?,?,'lead',?,?,?,?,?,'2026-11-29T00:05:00Z')",
                        (
                            rep_ref, fkind, f"fk_{fkind}", dec_ref,
                            info["ts_art"]["artifact_ref"], info["ts_art"]["sha256"],
                            "job_admitted" if fkind == "action_materialized" else None,
                            info["jid_s2"] if fkind == "action_materialized" else None,
                        ),
                    )
                fb.conn.execute(
                    "INSERT INTO p0_branch_adopted_versions("
                    "run_id,branch_id,artifact_role,artifact_ref,artifact_sha256,decision_ref,event_id,adopted_at"
                    ") VALUES('gxr_r12','run','target_spec',?,?,?,1,'2026-11-29T00:02:00Z')",
                    (info["ts_art"]["artifact_ref"], info["ts_art"]["sha256"], dec_ref),
                )

                # Upgrade Stage-2 cohort to exact Repair 2 4-source topology_evidence (gx_added_annotation.appended=True,
                # raw_model_connectivity.present=False) + orthogonal required_dimensions + -1.0 inherit sentinels!
                s2_coh_path = info["s2_cohort_art"]["path"]
                s2_coh_doc = json.loads(s2_coh_path.read_text(encoding="utf-8"))
                cand = s2_coh_doc["candidates"][0]
                cand["topology_evidence"] = {
                    "input_closure_requirement": {"chemistry": "head_to_tail_amide", "cyclic_requested": True, "source": "target_spec.design_constraints.chemistry"},
                    "raw_model_connectivity": {"present": False, "declared_connections": 0, "connection_ids": [], "inspected_before_gx_annotation": True},
                    "gx_added_annotation": {"appended": True, "counts_as_independent_evidence": False, "reason": "GX appended _struct_conn after raw check"},
                    "coordinate_measured_closure": {"atom_pair": "C_last-N_first", "raw_bond_length_angstrom": 1.32, "accepted_range_angstrom": [1.28, 1.38], "in_range": True},
                }
                cand["verdicts"] = {
                    "geometry_verdict": "PASS",
                    "site_contact_verdict": "PASS",
                    "pose_preservation_verdict": "FAIL",  # Diagnostic only (not in required_dimensions!)
                    "confidence_gate_verdict": "N/A",
                    "overall_verdict": "PROMOTABLE",
                    "passed_all": True,
                    "applicable_scope": "complex_site_targeted",
                    "required_dimensions": ["geometry", "site_contact"],
                    "rejection_reasons": [],
                    "insufficient_evidence_reasons": [],
                }
                # Remove legacy top-level verdict keys so verdicts dict is authoritative
                for k in ("geometry_verdict", "site_contact_verdict", "pose_preservation_verdict", "overall_verdict", "passed_all", "rejection_reasons"):
                    cand.pop(k, None)
                s2_coh_path.write_text(json.dumps(s2_coh_doc, indent=2), encoding="utf-8")
                new_sha = _sha256_file(s2_coh_path)
                fb.conn.execute("UPDATE artifacts SET sha256=?, bytes=? WHERE artifact_ref=?", (new_sha, s2_coh_path.stat().st_size, info["s2_cohort_art"]["artifact_ref"]))
                for tbl, col in (("jobs", "outcome_json"), ("p0_execution_manifests", "completion_json")):
                    doc = json.loads(fb.conn.execute(f"SELECT {col} FROM {tbl} WHERE job_id=?", (info["jid_s2"],)).fetchone()[0])
                    for o in doc["outputs"]:
                        if o["output_name"] == "candidate-cohort.json":
                            o["sha256"] = new_sha
                            o["runner_sha256"] = new_sha
                    fb.conn.execute(f"UPDATE {tbl} SET {col}=? WHERE job_id=?", (_canonical_json(doc), info["jid_s2"]))
                # Set -1.0 inherit sentinels in Stage-2 admission parameters + verified bvv!
                adm_doc = json.loads(fb.conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", (info["jid_s2"],)).fetchone()[0])
                adm_doc["parameters"] = {"forbidden_clearance_angstrom": -1.0, "max_pose_rmsd_angstrom": -1.0, "hotspot_contact_cutoff": 4.0}
                adm_doc["branch_version_verification"] = {
                    "status": "verified",
                    "branch_id": "run",
                    "governing_decision_ref": dec_ref,
                    "checked_roles": [{"role": "target_spec", "status": "verified"}],
                }
                adm_json = _canonical_json(adm_doc)
                adm_sha = _sha256_bytes(adm_json.encode("utf-8"))
                comp_doc = json.loads(fb.conn.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?", (info["jid_s2"],)).fetchone()[0])
                comp_doc["admission_sha256"] = adm_sha
                comp_json = _canonical_json(comp_doc)
                fb.conn.execute(
                    "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=?, completion_json=?, completion_sha256=? WHERE job_id=?",
                    (adm_json, adm_sha, comp_json, _sha256_bytes(comp_json.encode("utf-8")), info["jid_s2"]),
                )
                fb.conn.commit()
            finally:
                fb.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertTrue(res["passed"], f"Repair 1+2 interop run failed: {res['errors']}")
            self.assertEqual(res["strict_v2_verdict"], "PASS")
            self.assertEqual(res["checks"]["lineage"]["handoff_facts_verified"], 4)
            self.assertEqual(res["checks"]["lineage"]["branch_adopted_versions_checked"], 1)

            # Tamper: claim gx_added_annotation counts_as_independent_evidence=True -> MUST FAIL!
            s2_coh_doc = json.loads(info["s2_cohort_art"]["path"].read_text(encoding="utf-8"))
            s2_coh_doc["candidates"][0]["topology_evidence"]["gx_added_annotation"]["counts_as_independent_evidence"] = True
            info["s2_cohort_art"]["path"].write_text(json.dumps(s2_coh_doc, indent=2), encoding="utf-8")
            tamper_sha = _sha256_file(info["s2_cohort_art"]["path"])
            conn = sqlite3.connect(state / "gx.db")
            try:
                conn.execute("UPDATE artifacts SET sha256=?, bytes=? WHERE artifact_ref=?", (tamper_sha, info["s2_cohort_art"]["path"].stat().st_size, info["s2_cohort_art"]["artifact_ref"]))
                for tbl, col in (("jobs", "outcome_json"), ("p0_execution_manifests", "completion_json")):
                    doc = json.loads(conn.execute(f"SELECT {col} FROM {tbl} WHERE job_id=?", (info["jid_s2"],)).fetchone()[0])
                    for o in doc["outputs"]:
                        if o["output_name"] == "candidate-cohort.json":
                            o["sha256"] = tamper_sha
                            o["runner_sha256"] = tamper_sha
                    conn.execute(f"UPDATE {tbl} SET {col}=? WHERE job_id=?", (_canonical_json(doc), info["jid_s2"]))
                conn.commit()
            finally:
                conn.close()
            res_tamper = auditor.audit_state(state, require_complete=True, require_v2=True)
            self.assertFalse(res_tamper["passed"])
            self.assertTrue(any("counts_as_independent_evidence" in e for e in res_tamper["errors"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
