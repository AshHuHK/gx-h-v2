#!/usr/bin/env python3
"""Comprehensive Repair v2.1 test suite for Gate 11 auditor & portable replay bundle exporter.

Covers all five GX-H Repair v2.1 requirements:
  1. Unified frozen EvaluationCriteria authority in Gate 11:
     - Production boltz2_cofold_eval@2 (geometry=PASS, site_contact=PASS, diagnostic
       pose_preservation=FAIL -> PROMOTABLE) passes Gate 11 strict audit.
     - Standalone gx.evaluation_criteria/1 and embedded gx.target_spec/2.evaluation_criteria.
     - Tampered downstream required_dimensions contradicting frozen EvaluationCriteria FAILS.
     - gx.candidate_cohort/3 + Stage-1 @3 inherited gx_added_annotation & chemical_geometry_checks.
  2. Strict bundle isolation & portable replay bundle exporter (scripts/export_run_audit_bundle.py):
     - AST pure-stdlib verification (zero gx_core or plugin imports) for BOTH auditor and exporter.
     - SQLite WAL/SHM folding via .backup() leaving gx.db untouched/immutable.
     - Strict secret redaction across API keys, GitHub tokens, Bearer tokens, JWTs, env vars,
       access/refresh/id tokens, cookies, and JSON-encoded tool arguments while preserving
       valid JSONL structure and 64-hex SHA-256 digests.
     - Offline replay in isolated /tmp dir passes --strict-bundle; external-only rollout FAILS closed.
  3. Artifact ledger classification (present - expected):
     - Classifies required_matched, declared_optional_or_auxiliary, unregistered_or_unexpected.
     - Catches stray undeclared non-job artifacts and untracked on-disk job files.
  4. Penetrating p0_report_handoff_facts verification & handoff_trace_table:
     - Verifies summary_delivered, explicit_body_read (Kimi + OAuth DynamicToolCall receipts),
       decision_cited, and action_materialized.
     - Fails closed on fabricated decision_cited, misattributed actor_kind (module <-> lead),
       nonexistent action_ref, or missing/error rollout tool call receipt.
  5. Decoupled unique_molecules vs evaluation_records:
     - Same canonical molecule evaluated twice in Stage 2 (one PROMOTABLE, one REJECTED under
       stricter frozen criteria) preserves BOTH records with zero overwrite.
  6. Live Mode A end-to-end replay verification on /tmp/gx-repair-v2/live-mode-a-v2-clean
     (gxr_01m8mwgv4qh1am1h26): all 27 auxiliary artifacts classified, 0 unregistered, 63/63
     handoff facts verified, 100% offline --strict-bundle --require-v2 PASS.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDITOR_PATH = Path(__file__).resolve().parent / "audit_macrocycle_capstone.py"
EXPORTER_PATH = REPO_ROOT / "scripts" / "export_run_audit_bundle.py"
LIVE_MODE_A_STATE = Path("/tmp/gx-repair-v2/live-mode-a-v2-clean")
LIVE_MODE_A_RUN_ID = "gxr_01m8mwgv4qh1am1h26"

if str(AUDITOR_PATH.parent) not in sys.path:
    sys.path.insert(0, str(AUDITOR_PATH.parent))
if str(EXPORTER_PATH.parent) not in sys.path:
    sys.path.insert(0, str(EXPORTER_PATH.parent))

import audit_macrocycle_capstone as auditor  # noqa: E402
import export_run_audit_bundle as exporter  # noqa: E402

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
    binder_rot_z_deg: float = 0.0,
    binder_shift: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> str:
    """Build a deterministic 2-chain mmCIF (target A + cyclic binder B).

    When binder_rot_z_deg=180.0 on a symmetric ring of radius 7.0 A:
      - Closure bond remains exact (closure_bond_A), intra-ring clashes remain 0.
      - Target hotspot A:10 (below ring at z=-hotspot_dist_A) remains contacted (<= hotspot_dist_A).
      - Target forbidden A:160 (below ring at z=-forbidden_dist_A) remains cleared (>= forbidden_dist_A).
      - Binder-aligned CA RMSD = 0.0 A, while target-aligned complex pose RMSD = ~14.0 A > 5.0 A!
    """
    n = len(binder_seq)
    assert n >= 6
    radius = 7.0
    sx, sy, sz = binder_shift
    rad = math.radians(binder_rot_z_deg)
    cos_r, sin_r = math.cos(rad), math.sin(rad)

    def _rot_shift(x: float, y: float, z: float) -> tuple[float, float, float]:
        rx = cos_r * x - sin_r * y + sx
        ry = sin_r * x + cos_r * y + sy
        return rx, ry, z + sz

    lines = [
        "data_macrocycle_v21_test",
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

    t_mid = 2.0 * math.pi * ((n // 2) + 0.5) / n
    hot_x = radius * math.cos(t_mid)
    hot_y = radius * math.sin(t_mid)
    t_0 = 2.0 * math.pi * 0.5 / n
    ca0_x = radius * math.cos(t_0)
    ca0_y = radius * math.sin(t_0)

    # Fixed rigid target chain A
    add_atom("A", 1, 10, "ALA", "N", "N", hot_x - 1.2, hot_y, -hotspot_dist_A - 1.0)
    add_atom("A", 1, 10, "ALA", "CA", "C", hot_x, hot_y, -hotspot_dist_A)
    add_atom("A", 1, 10, "ALA", "C", "C", hot_x + 1.2, hot_y, -hotspot_dist_A - 1.0)

    add_atom("A", 2, 11, "GLY", "N", "N", -18.0, -5.0, -15.0)
    add_atom("A", 2, 11, "GLY", "CA", "C", -17.0, -5.0, -15.0)
    add_atom("A", 2, 11, "GLY", "C", "C", -16.0, -5.0, -15.0)

    add_atom("A", 3, 12, "VAL", "N", "N", -15.0, 5.0, -20.0)
    add_atom("A", 3, 12, "VAL", "CA", "C", -14.0, 5.0, -20.0)
    add_atom("A", 3, 12, "VAL", "C", "C", -13.0, 5.0, -20.0)

    fz = -forbidden_dist_A
    add_atom("A", 4, 160, "SER", "N", "N", ca0_x + 1.2, ca0_y, fz - 1.0)
    add_atom("A", 4, 160, "SER", "CA", "C", ca0_x, ca0_y, fz)
    add_atom("A", 4, 160, "SER", "C", "C", ca0_x + 1.2, ca0_y + 1.0, fz - 1.0)

    half_gap = closure_bond_A / 2.0
    for idx, aa in enumerate(binder_seq):
        comp = AA1_TO_3.get(aa, "ALA")
        theta = 2.0 * math.pi * (idx + 0.5) / n
        cx = radius * math.cos(theta)
        cy = radius * math.sin(theta)
        tx, ty = -math.sin(theta), math.cos(theta)
        n_pt = (radius, +half_gap, 0.0) if idx == 0 else (cx - 0.55 * tx, cy - 0.55 * ty, 0.0)
        ca_pt = (cx, cy, 0.0)
        c_pt = (radius, -half_gap, 0.0) if idx == n - 1 else (cx + 0.55 * tx, cy + 0.55 * ty, 0.0)
        o_pt = (c_pt[0], c_pt[1], 1.23)
        for aname, elem, pt in (("N", "N", n_pt), ("CA", "C", ca_pt), ("C", "C", c_pt), ("O", "O", o_pt)):
            rx, ry, rz = _rot_shift(*pt)
            add_atom("B", idx + 1, idx + 1, comp, aname, elem, rx, ry, rz)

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


def _make_v2_topology_evidence(
    bond_raw: float,
    *,
    raw_present: bool,
    gx_appended: bool,
    inherited: bool = False,
) -> dict[str, Any]:
    bond_ok = 1.28 <= bond_raw <= 1.38
    gx_ann: dict[str, Any] = {
        "appended": gx_appended,
        "counts_as_independent_evidence": False,
        "reason": "GX convenience annotation only; never counts as independent evidence",
    }
    if inherited:
        gx_ann["inherited_from_upstream"] = True
    return {
        "input_closure_requirement": {
            "chemistry": "head_to_tail_amide",
            "cyclic_requested": True,
            "source": "target_spec.design_constraints.chemistry",
        },
        "raw_model_connectivity": {
            "present": raw_present,
            "declared_connections": 1 if raw_present else 0,
            "connection_ids": ["covale1"] if raw_present else [],
            "inspected_before_gx_annotation": True,
        },
        "gx_added_annotation": gx_ann,
        "coordinate_measured_closure": {
            "atom_pair": "C_last-N_first",
            "raw_bond_length_angstrom": bond_raw,
            "accepted_range_angstrom": [1.28, 1.38],
            "in_range": bond_ok,
        },
    }


def _init_v21_db(db_path: Path, *, wal_mode: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL")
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
            provenance_json TEXT DEFAULT '{}',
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
        CREATE TABLE v6_decision_tasks (
            task_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            context_ref TEXT,
            visible_refs_json TEXT NOT NULL DEFAULT '[]'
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
        CREATE TABLE v6_branches (
            branch_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            decision_ref TEXT,
            spec_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            stop_decision_ref TEXT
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
        CREATE TABLE v6_claims (
            claim_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN'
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
        CREATE TABLE p0_v6_native_calls (
            thread_id TEXT NOT NULL,
            call_id TEXT NOT NULL,
            turn_id TEXT,
            request_json TEXT NOT NULL
        );
        CREATE TABLE p0_root_calls (
            thread_id TEXT NOT NULL,
            call_id TEXT NOT NULL,
            turn_id TEXT,
            request_sha TEXT,
            result_json TEXT NOT NULL
        );
        CREATE TABLE p0_root_deliveries (
            run_id TEXT NOT NULL,
            event_id INTEGER,
            thread_id TEXT,
            turn_id TEXT,
            text_sha256 TEXT,
            state TEXT,
            method TEXT
        );
        CREATE TABLE research_contexts (
            context_ref TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            snapshot_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE sources (
            source_id TEXT PRIMARY KEY,
            blob_artifact_ref TEXT,
            provenance_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE submissions (
            submission_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            artifact_refs_json TEXT NOT NULL DEFAULT '[]',
            records_artifact_ref TEXT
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
    conn.commit()
    return conn


class V21RunBuilder:
    """Builder for production-faithful v2/v2.1 macrocycle runs with frozen EvaluationCriteria."""

    def __init__(self, state_dir: Path, *, wal_mode: bool = False) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.conn = _init_v21_db(state_dir / "gx.db", wal_mode=wal_mode)
        self._seq = 0

    def close(self) -> None:
        self.conn.close()

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:04d}"

    def write_artifact(
        self,
        run_id: str,
        *,
        rel_path: str,
        content: bytes | str,
        kind: str,
        job_id: str | None = None,
        task_id: str | None = None,
        namespace: str | None = None,
        origin: str = "JOB_OUTPUT",
        provenance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        aref = self._next_id("gxa")
        ns = namespace or (f"{run_id}/jobs/{job_id}" if job_id else f"{run_id}/inputs")
        raw = content.encode("utf-8") if isinstance(content, str) else content
        sha = _sha256_bytes(raw)
        disk_p = self.state_dir / "artifacts" / ns / rel_path
        disk_p.parent.mkdir(parents=True, exist_ok=True)
        disk_p.write_bytes(raw)
        self.conn.execute(
            "INSERT INTO artifacts(artifact_ref,run_id,task_id,job_id,kind,namespace,rel_path,bytes,sha256,origin,provenance_json,published,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,1,'2026-11-30T00:00:00Z')",
            (aref, run_id, task_id, job_id, kind, ns, rel_path, len(raw), sha, origin, _canonical_json(provenance or {})),
        )
        return {
            "artifact_ref": aref,
            "job_id": job_id,
            "task_id": task_id,
            "namespace": ns,
            "rel_path": rel_path,
            "output_name": auditor.normalize_output_name(rel_path),
            "kind": kind,
            "bytes": len(raw),
            "sha256": sha,
            "runner_sha256": sha,
            "path": disk_p,
        }

    def add_job(
        self,
        run_id: str,
        *,
        job_id: str,
        capability_id: str,
        capability_version: str,
        inputs: list[dict[str, Any]],
        output_declarations: list[dict[str, Any]],
        outputs: list[dict[str, Any]],
        parameters: dict[str, Any],
        branch_id: str = "branch_main",
        status: str = "SUCCEEDED",
    ) -> str:
        input_pins = [
            {"role": i["role"], "artifact_ref": i["artifact_ref"], "sha256": i["sha256"], "bytes": i.get("bytes", 0)}
            for i in inputs
        ]
        in_man = self.write_artifact(
            run_id,
            rel_path=f"manifests/{job_id}-inputs.json",
            content=json.dumps({"inputs": input_pins}),
            kind="input_manifest",
            origin="BACKEND",
        )
        adm = {
            "schema": "gx.execution-manifest.admission/2",
            "job_id": job_id,
            "run_id": run_id,
            "capability": {"id": capability_id, "version": capability_version},
            "inputs": input_pins,
            "input_manifest": {"artifact_ref": in_man["artifact_ref"], "sha256": in_man["sha256"]},
            "parameters": parameters,
            "output_declarations": output_declarations,
            "branch_version_verification": {"verified": True, "status": "VERIFIED", "branch_id": branch_id},
        }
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
            "job_id": job_id,
            "status": status,
            "outputs": out_entries,
            "logs": [],
        }
        comp_json = _canonical_json(comp)
        comp_sha = _sha256_bytes(comp_json.encode("utf-8"))
        self.conn.execute(
            "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,input_manifest_ref,submit_intent_json,outcome_json,exit_code,created_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,'2026-11-30T00:00:00Z','2026-11-30T00:01:00Z')",
            (
                job_id, run_id, capability_id, capability_version, "boltz2_latest", status,
                in_man["artifact_ref"], _canonical_json({"parameters": parameters}),
                _canonical_json({"outputs": out_entries}),
            ),
        )
        self.conn.execute(
            "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
            (job_id, adm_json, adm_sha, comp_json, comp_sha),
        )
        self.conn.execute(
            "INSERT INTO v6_nodes(node_id,run_id,branch_id,spec_json,status,job_id) VALUES(?,?,?,?,?,?)",
            (
                f"node_{job_id}", run_id, branch_id,
                _canonical_json({"capability": f"{capability_id}@{capability_version}"}),
                status, job_id,
            ),
        )
        return job_id

    def write_rollout_with_calls(
        self,
        run_id: str,
        *,
        thread_id: str,
        turn_id: str,
        provider: str,
        model: str,
        pool_id: str,
        tool_calls: list[dict[str, Any]] | None = None,
        extra_rows: list[dict[str, Any]] | None = None,
        custom_path: Path | None = None,
    ) -> Path:
        if custom_path is not None:
            rpath = custom_path
        else:
            home_sub = "codex_home_kimi" if pool_id == "kimi" else "codex_home_oauth"
            rpath = self.state_dir / home_sub / "sessions" / f"rollout-2026-{thread_id}.jsonl"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rows: list[dict[str, Any]] = [
            {"type": "session_meta", "payload": {"id": thread_id, "session_id": thread_id, "model_provider": provider}},
            {"type": "event_msg", "payload": {"type": "turn_started", "turn_id": turn_id}},
            {"type": "turn_context", "payload": {"turn_id": turn_id, "model": model}},
            {"type": "token_usage_record", "payload": {"turn_id": turn_id, "thread_id": thread_id, "response_id": f"resp_{turn_id}"}},
        ]
        for tc in (tool_calls or []):
            style = tc.get("style", "responses")
            if style == "dynamic":
                rows.append({
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "item": {
                            "type": "DynamicToolCall",
                            "id": tc["call_id"],
                            "tool": tc.get("name", "gx_read_artifact"),
                            "arguments": tc.get("arguments", {}),
                            "status": "failed" if tc.get("is_error") else "completed",
                            "content_items": [{"type": "inputText", "text": tc.get("output", "{\"ok\":true}")}],
                        },
                    },
                })
            else:
                rows.append({
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "turn_id": turn_id,
                        "call_id": tc["call_id"],
                        "name": tc.get("name", "gx_read_artifact"),
                        "arguments": json.dumps(tc.get("arguments", {})),
                    },
                })
                rows.append({
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "turn_id": turn_id,
                        "call_id": tc["call_id"],
                        "is_error": bool(tc.get("is_error", False)),
                        "output": tc.get("output", "{\"ok\":true}"),
                    },
                })
        rows.extend(extra_rows or [])
        rows.append({"type": "event_msg", "payload": {"type": "turn_complete", "turn_id": turn_id}})
        rpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.conn.execute(
            "INSERT OR REPLACE INTO p0_usage_host_histories(thread_id,run_id,root_id,path) VALUES(?,?,?,?)",
            (thread_id, run_id, thread_id, str(rpath)),
        )
        return rpath

    def build_production_v2_run(
        self,
        run_id: str,
        *,
        binder_seq: str = "TVTVNGVTVRTPTG",
        pose_required: bool = False,
        site_required: bool = True,
        max_pose_rmsd: float = 5.0,
        stage2_rot_z_deg: float = 180.0,
        pass_standalone_ec: bool = True,
        tamper_downstream_req_dims: list[str] | None = None,
        stage1_version: str = "2",
        stage1_inherited_gx_ann: bool = False,
        stage1_chem_geom_checks: dict[str, Any] | None = None,
        external_oauth_rollout_dir: Path | None = None,
        inject_secrets_in_rollout: bool = False,
    ) -> dict[str, Any]:
        """Build a full production-faithful v2/v2.1 run with real frozen EvaluationCriteria & handoffs."""
        in_target = self.write_artifact(
            run_id, rel_path="6EQE.cif", content=_make_target_only_mmcif(), kind="run_input", origin="INGEST"
        )
        self.conn.execute(
            "INSERT INTO runs(run_id,project_ref,objective,status,inputs_json,host_json,created_at,updated_at) "
            "VALUES(?,'proj','Macrocycle v2.1 test','COMPLETED',?,'{}','2026-11-30T00:00:00Z','2026-11-30T00:10:00Z')",
            (run_id, _canonical_json({"files": [{"artifact_ref": in_target["artifact_ref"], "role": "structure"}]})),
        )
        self.conn.execute(
            "INSERT INTO v6_goals(run_id,goal,goal_version,materials_json,status) VALUES(?,'Macrocycle v2.1',1,?,'CLOSED')",
            (run_id, _canonical_json([{"artifact_ref": in_target["artifact_ref"]}])),
        )
        self.conn.execute(
            "INSERT INTO v6_branches(branch_id,run_id,status) VALUES('branch_main',?,'ACTIVE')",
            (run_id,),
        )

        # Stage 0: macrocycle-target-prep@2 with gx.target_spec/2 + standalone gx.evaluation_criteria/1
        jid_prep = self._next_id("gxj_prep")
        prep_cif = self.write_artifact(
            run_id, rel_path="files/prepared-target.cif", content=_make_target_only_mmcif(),
            kind="mmcif_structure", job_id=jid_prep,
        )
        applicable_scope = (
            "complex_site_and_pose" if (site_required and pose_required) else
            "complex_site_targeted" if site_required else
            "complex_pose_targeted" if pose_required else
            "complex_geometry_only"
        )
        embedded_ec = {
            "criteria_version": "1.1.0",
            "frozen_at_goal_version": 1,
            "frozen_at_branch_revision": "0",
            "applicable_scope": applicable_scope,
            "dimensions": {
                "geometry": {
                    "required": True,
                    "closure_required": True,
                    "chemistry": "head_to_tail_amide",
                    "bond_range_angstrom": [1.28, 1.38],
                    "min_clash_angstrom": 2.0,
                    "forbidden_clearance_angstrom": 4.0,
                },
                "site_contact": {
                    "required": site_required,
                    "hotspot_origin": "pi_specified",
                    "contact_cutoff_angstrom": 4.0,
                    "min_hotspot_hits": 1,
                    "min_hotspot_coverage": 0.0,
                },
                "pose_preservation": {
                    "required": pose_required,
                    "max_pose_rmsd_angstrom": max_pose_rmsd,
                },
            },
            "confidence_gates": [],
        }
        target_spec_doc = {
            "schema": "gx.target_spec/2",
            "target_id": "test_target_v21",
            "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
            "structure": {"artifact_ref": "prepared-target.cif", "format": "mmcif", "sha256": prep_cif["sha256"]},
            "numbering": [],
            "hotspot_origin": "pi_specified",
            "hotspot_residues": [{"chain": "A", "number": 10, "scheme": "author", "expected_residue": "ALA"}],
            "forbidden_residues": [{"chain": "A", "number": 160, "scheme": "author", "expected_residue": "SER"}],
            "forbidden_clearance_angstrom": 4.0,
            "design_constraints": {"chemistry": "head_to_tail_amide", "length_range": {"min": 10, "max": 16}},
            "evaluation_criteria": embedded_ec,
        }
        ts_art = self.write_artifact(
            run_id, rel_path="files/target-spec.json", content=json.dumps(target_spec_doc, indent=2),
            kind="gx_target_spec", job_id=jid_prep,
        )
        standalone_ec_doc = {
            "schema": "gx.evaluation_criteria/1",
            "target_id": "test_target_v21",
            "hotspot_origin": "pi_specified",
            "target_spec_sha256": ts_art["sha256"],
            **embedded_ec,
        }
        ec_art = self.write_artifact(
            run_id, rel_path="files/evaluation-criteria.json", content=json.dumps(standalone_ec_doc, indent=2),
            kind="gx_evaluation_criteria", job_id=jid_prep,
        )
        xw_art = self.write_artifact(
            run_id, rel_path="files/residue-crosswalk.json", content=json.dumps({"target_id": "test_target_v21"}),
            kind="json_report", job_id=jid_prep,
        )
        self.add_job(
            run_id, job_id=jid_prep, capability_id="macrocycle-target-prep", capability_version="2",
            inputs=[{"role": "structure", **in_target}],
            output_declarations=[
                {"name": "target-spec.json", "kind": "file:gx_target_spec", "required": True},
                {"name": "evaluation-criteria.json", "kind": "file:gx_evaluation_criteria", "required": True},
                {"name": "prepared-target.cif", "kind": "file:mmcif_structure", "required": True},
                {"name": "residue-crosswalk.json", "kind": "file:json_report", "required": True},
            ],
            outputs=[ts_art, ec_art, prep_cif, xw_art],
            parameters={"hotspot_origin": "pi_specified"},
        )

        # Stage 1a: macrocycle-boltzgen-generate@2
        jid_gen = self._next_id("gxj_gen")
        gen_cif_txt = _make_complex_mmcif(binder_seq, closure_bond_A=1.33, include_struct_conn=True, forbidden_dist_A=12.0, hotspot_dist_A=3.2)
        gen_struct = self.write_artifact(
            run_id, rel_path="files/structures/boltzgen-000.cif", content=gen_cif_txt, kind="mmcif_structure", job_id=jid_gen
        )
        gen_log = self.write_artifact(
            run_id, rel_path="files/upstream-run.log", content="# boltzgen ok\n", kind="upstream_log", job_id=jid_gen
        )
        ckey = auditor.canonical_entity_key_for(binder_seq)
        gen_cohort_doc = {
            "schema": "gx.candidate_cohort/2",
            "cohort_id": f"bg-{run_id}",
            "target_id": "test_target_v21",
            "produced_by": {"capability": "macrocycle-boltzgen-generate@2"},
            "candidates": [{
                "candidate_id": "boltzgen-000",
                "chemistry": "head_to_tail_amide",
                "sequence": binder_seq,
                "length": len(binder_seq),
                "canonical_entity_key": ckey,
                "closure": {"declared_connections": 1, "bond_length_in_range": True, "bond_length_angstrom": 1.33, "accepted_range_angstrom": [1.28, 1.38]},
                "topology_evidence": _make_v2_topology_evidence(1.33, raw_present=not stage1_inherited_gx_ann, gx_appended=stage1_inherited_gx_ann),
                "verdicts": {
                    "geometry_verdict": "PASS", "site_contact_verdict": "N/A", "pose_preservation_verdict": "N/A",
                    "confidence_gate_verdict": "N/A", "overall_verdict": "PROMOTABLE", "passed_all": True,
                    "applicable_scope": "stage1_geometry", "required_dimensions": ["geometry"],
                    "rejection_reasons": [], "insufficient_evidence_reasons": [],
                },
                "raw_measurements": {"closure_bond_length_angstrom": 1.33, "min_forbidden_clearance_angstrom": 12.0},
                "structure": {"artifact_ref": "structures/boltzgen-000.cif", "format": "mmcif", "sha256": gen_struct["sha256"]},
                "scores": [], "filters": [],
            }],
            "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1, "stage_counts": []},
        }
        gen_cohort = self.write_artifact(
            run_id, rel_path="files/candidate-cohort.json", content=json.dumps(gen_cohort_doc, indent=2),
            kind="gx_candidate_cohort", job_id=jid_gen,
        )
        self.add_job(
            run_id, job_id=jid_gen, capability_id="macrocycle-boltzgen-generate", capability_version="2",
            inputs=[{"role": "structure", **prep_cif}, {"role": "target_spec", **ts_art}],
            output_declarations=[
                {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True},
                {"name": "structures", "kind": "dir:mmcif_structure", "required": False},
                {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True},
            ],
            outputs=[gen_cohort, gen_struct, gen_log],
            parameters={"forbidden_clearance_angstrom": -1.0},
        )

        # Stage 1b: macrocycle-stage1-filter (@2 or @3 with cohort/3)
        jid_s1 = self._next_id("gxj_s1")
        s1_schema = "gx.candidate_cohort/3" if stage1_version == "3" else "gx.candidate_cohort/2"
        s1_chem_failed = bool(
            isinstance(stage1_chem_geom_checks, dict)
            and (stage1_chem_geom_checks.get("passed") is False or stage1_chem_geom_checks.get("verdict") == "FAIL")
        )
        s1_pass = not s1_chem_failed
        s1_outputs: list[dict[str, Any]] = []
        s1_pass_cif = None
        if s1_pass:
            s1_pass_cif = self.write_artifact(
                run_id, rel_path="files/passing-candidate.cif", content=gen_cif_txt, kind="mmcif_structure", job_id=jid_s1
            )
            s1_outputs.append(s1_pass_cif)
        s1_cand: dict[str, Any] = {
            "candidate_id": "stage1-000",
            "chemistry": "head_to_tail_amide",
            "sequence": binder_seq,
            "length": len(binder_seq),
            "canonical_entity_key": ckey,
            "closure": {"declared_connections": 1, "bond_length_in_range": True, "bond_length_angstrom": 1.33, "accepted_range_angstrom": [1.28, 1.38]},
            "topology_evidence": _make_v2_topology_evidence(
                1.33,
                raw_present=not stage1_inherited_gx_ann,
                gx_appended=stage1_inherited_gx_ann,
                inherited=stage1_inherited_gx_ann,
            ),
            "verdicts": {
                "geometry_verdict": "PASS" if s1_pass else "FAIL",
                "site_contact_verdict": "N/A",
                "pose_preservation_verdict": "N/A",
                "confidence_gate_verdict": "N/A",
                "overall_verdict": "PROMOTABLE" if s1_pass else "REJECTED",
                "passed_all": s1_pass,
                "applicable_scope": "stage1_geometry",
                "required_dimensions": ["geometry"],
                "rejection_reasons": [] if s1_pass else ["chemical_geometry_check_failed"],
                "insufficient_evidence_reasons": [],
            },
            "raw_measurements": {"closure_bond_length_angstrom": 1.33, "min_forbidden_clearance_angstrom": 12.0},
            "structure": {
                "artifact_ref": "passing-candidate.cif" if s1_pass else "boltzgen-000.cif",
                "format": "mmcif",
                "sha256": s1_pass_cif["sha256"] if s1_pass_cif else gen_struct["sha256"],
            },
            "scores": [],
            "filters": [
                {"filter": "struct_conn_declared", "passed": True},
                {"filter": "closure_bond_length", "passed": True},
                {"filter": "intra_ring_steric_clash", "passed": True},
                {"filter": "forbidden_region_clearance", "passed": True},
            ],
        }
        if stage1_chem_geom_checks is not None:
            s1_cand["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"] = stage1_chem_geom_checks
        if stage1_version == "3":
            s1_cand["evaluation_id"] = f"eval_s1_{run_id}"
            s1_cand["evaluation_lineage"] = {
                "evaluation_id": f"eval_s1_{run_id}",
                "stage": "stage1_filter",
                "canonical_entity_key": ckey,
                "member_id": "boltzgen-000",
                "input_structure_sha256": gen_struct["sha256"],
                "target_spec_sha256": ts_art["sha256"],
                "parent_cohort_artifact_ref": "candidate-cohort.json",
                "parent_cohort_sha256": gen_cohort["sha256"],
                "evaluation_criteria_sha256": None,
                "raw_structure_sha256": None,
                "annotated_structure_sha256": gen_struct["sha256"],
            }
        s1_cohort = self.write_artifact(
            run_id,
            rel_path="files/candidate-cohort.json",
            content=json.dumps({
                "schema": s1_schema,
                "cohort_id": f"s1-{run_id}",
                "target_id": "test_target_v21",
                "produced_by": {"capability": f"macrocycle-stage1-filter@{stage1_version}"},
                "candidates": [s1_cand],
                "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1 if s1_pass else 0, "stage_counts": []},
            }, indent=2),
            kind="gx_candidate_cohort",
            job_id=jid_s1,
        )
        s1_qc = self.write_artifact(
            run_id,
            rel_path="files/stage1-qc.json",
            content=json.dumps({"schema": f"gx.macrocycle-stage1-qc/{stage1_version}", "input_sha256": gen_struct["sha256"], "passed": s1_pass, "verdicts": s1_cand["verdicts"]}),
            kind="json_report",
            job_id=jid_s1,
        )
        s1_outputs.extend([s1_cohort, s1_qc])
        s1_inputs = [{"role": "structure", **gen_struct}, {"role": "target_spec", **ts_art}]
        if stage1_version == "3":
            s1_inputs.append({"role": "parent_cohort", **gen_cohort})
        self.add_job(
            run_id, job_id=jid_s1, capability_id="macrocycle-stage1-filter", capability_version=stage1_version,
            inputs=s1_inputs,
            output_declarations=[
                {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True},
                {"name": "passing-candidate.cif", "kind": "file:mmcif_structure", "required": False},
                {"name": "stage1-qc.json", "kind": "file:json_report", "required": True},
            ],
            outputs=s1_outputs,
            parameters={"bond_min_angstrom": 1.28, "bond_max_angstrom": 1.38, "forbidden_clearance_angstrom": -1.0, "require_struct_conn": "true"},
        )

        # Stage 2: macrocycle-boltz2-cofold-eval@2 (exact production verdicts!)
        jid_s2 = None
        s2_cohort = None
        if s1_pass_cif is not None:
            jid_s2, s2_cohort = self.add_stage2_job(
                run_id,
                input_cif_art=s1_pass_cif,
                ts_art=ts_art,
                ec_art=ec_art if pass_standalone_ec else None,
                binder_seq=binder_seq,
                rot_z_deg=stage2_rot_z_deg,
                pose_required=pose_required,
                site_required=site_required,
                max_pose_rmsd=max_pose_rmsd,
                tamper_downstream_req_dims=tamper_downstream_req_dims,
            )

        # Dual-pool roots + real tool call receipts + penetrating 4-fact handoffs!
        lead_task = self._next_id("gxt_lead")
        mod_id = f"mod_{run_id}"
        mod_task = self._next_id("gxt_mod")
        lead_thread = f"thr_lead_{run_id}"
        lead_turn = f"turn_lead_{run_id}"
        mod_thread = f"thr_mod_{run_id}"
        mod_turn = f"turn_mod_{run_id}"

        self.conn.execute(
            "INSERT INTO v6_decision_tasks(task_id,run_id,scope) VALUES(?,?,'run')",
            (lead_task, run_id),
        )
        self.conn.execute(
            "INSERT INTO v6_decision_tasks(task_id,run_id,scope) VALUES(?,?,?)",
            (mod_task, run_id, f"module:{mod_id}"),
        )
        self.conn.execute(
            "INSERT INTO p0_roots(root_key,run_id,task_id,role,pool_id,seat_category,provider,model,effort,state,thread_id) "
            "VALUES(?,?,?, 'planner', 'kimi', 'run_lead', 'kimi', 'k3.1-pro', 'high', 'bound', ?)",
            (f"rk_lead_{run_id}", run_id, lead_task, lead_thread),
        )
        self.conn.execute(
            "INSERT INTO p0_roots(root_key,run_id,task_id,role,pool_id,seat_category,provider,model,effort,state,thread_id) "
            "VALUES(?,?,?, 'evidence_reviewer', 'oauth', 'evidence_audit', 'openai', 'gpt-6.2-astra', 'high', 'bound', ?)",
            (f"rk_mod_{run_id}", run_id, mod_task, mod_thread),
        )
        self.conn.execute(
            "INSERT INTO p0_scope_seats(run_id,scope,pool_id,model_provider,model,reasoning_effort,seat_category,role) "
            "VALUES(?,'run','kimi','kimi','k3.1-pro','high','run_lead','planner')",
            (run_id,),
        )
        self.conn.execute(
            "INSERT INTO p0_scope_seats(run_id,scope,pool_id,model_provider,model,reasoning_effort,seat_category,role) "
            "VALUES(?,?,'oauth','openai','gpt-6.2-astra','high','evidence_audit','evidence_reviewer')",
            (run_id, f"module:{mod_id}"),
        )
        self.conn.execute(
            "INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,total_tokens,metering_reason) VALUES(?,?,'completed',4000,NULL)",
            (lead_thread, lead_turn),
        )
        self.conn.execute(
            "INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,total_tokens,metering_reason) VALUES(?,?,'completed',3500,NULL)",
            (mod_thread, mod_turn),
        )

        rep_art = self.write_artifact(
            run_id,
            rel_path=f"reports/{mod_id}.json",
            content=json.dumps({
                "researcher_statement": "Verified TargetSpec and frozen EvaluationCriteria before execution.",
                "findings": [{"statement": "Hotspots PI-specified; pose_preservation diagnostic only."}],
            }),
            kind="module_report_bundle",
            task_id=mod_task,
            origin="HOST_PUT",
        )
        dec_art = self.write_artifact(
            run_id,
            rel_path=f"decisions/dec_{run_id}.json",
            content=json.dumps({"decision": {"evidence_refs": [rep_art["artifact_ref"]], "ops": [{"op": "close_run"}]}}),
            kind="research_decision",
            task_id=lead_task,
            origin="HOST_PUT",
        )
        self.conn.execute(
            "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,status,snapshot_json) "
            "VALUES(?,?,?,'branch_main','evidence_audit','COMPLETE','{\"materials\":[]}')",
            (mod_id, run_id, f"module:{mod_id}"),
        )
        self.conn.execute(
            "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,receipt_json) VALUES(?,?,?,?)",
            (mod_id, run_id, rep_art["artifact_ref"], _canonical_json({"report_sha256": rep_art["sha256"]})),
        )
        self.conn.execute(
            "INSERT INTO v6_decisions(decision_ref,run_id,task_id,thread_id,turn_id,call_id,request_json,receipt_json) "
            "VALUES(?,?,?,?,?,'call_decide_01',?,?)",
            (
                dec_art["artifact_ref"], run_id, lead_task, lead_thread, lead_turn,
                _canonical_json({"decision": {"evidence_refs": [rep_art["artifact_ref"]], "ops": [{"op": "close_run"}]}}),
                _canonical_json({"resolved_ops": [{"op": "close_run"}]}),
            ),
        )
        self.conn.execute(
            "INSERT INTO p0_report_handoffs(report_ref,run_id,module_instance_id,handoff_state,pool_id,seat_category,provider,model,adopted_decision_ref) "
            "VALUES(?,?,?,'LEAD_ADOPTED','oauth','evidence_audit','openai','gpt-6.2-astra',?)",
            (rep_art["artifact_ref"], run_id, mod_id, dec_art["artifact_ref"]),
        )
        for st in ("REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED"):
            self.conn.execute(
                "INSERT INTO p0_report_handoff_transitions(run_id,report_ref,module_instance_id,state,thread_id,turn_id,at) "
                "VALUES(?,?,?,?,?,?,'2026-11-30T00:05:00Z')",
                (run_id, rep_art["artifact_ref"], mod_id, st, lead_thread, lead_turn),
            )

        lead_read_call = "gx_read_artifact_lead_01"
        mod_read_call = "exec-mod-read-01"

        extra_secret_rows: list[dict[str, Any]] = []
        if inject_secrets_in_rollout:
            extra_secret_rows.append({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "turn_id": lead_turn,
                    "api_key": "sk-proj-FAKE_SECRET_KEY_1234567890ABCD",
                    "access_token": "tok_access_secret_abcdef123456",
                    "refresh_token": "tok_refresh_secret_abcdef123456",
                    "id_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0X3VzZXIifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
                    "authorization": "Bearer super_secret_bearer_token_9876543210",
                    "cookie": "session=secret_cookie_value_xyz",
                    "content": (
                        "Debug leak: sk-live1234567890abcdef "
                        "ghp_1234567890abcdefghij1234567890abcd "
                        "github_pat_11ABCDEFG_1234567890abcdefghij "
                        "MOONSHOT_API_KEY=ms_secret_99887766 "
                        "KIMI_API_KEY=kimi_secret_55443322 "
                        "OPENAI_API_KEY=oa_secret_11223344 "
                        "Bearer my.secret.bearer.token.value12345 "
                        f"sha256_preserved={rep_art['sha256']}"
                    ),
                },
            })

        lead_rollout = self.write_rollout_with_calls(
            run_id,
            thread_id=lead_thread,
            turn_id=lead_turn,
            provider="kimi",
            model="k3.1-pro",
            pool_id="kimi",
            tool_calls=[{
                "style": "responses",
                "call_id": lead_read_call,
                "name": "gx_read_artifact",
                "arguments": {"ref": rep_art["artifact_ref"]},
                "output": json.dumps({"artifact_ref": rep_art["artifact_ref"], "eof": True}),
            }],
            extra_rows=extra_secret_rows,
        )
        oauth_custom_path = (
            external_oauth_rollout_dir / f"rollout-2026-{mod_thread}.jsonl"
            if external_oauth_rollout_dir is not None else None
        )
        mod_rollout = self.write_rollout_with_calls(
            run_id,
            thread_id=mod_thread,
            turn_id=mod_turn,
            provider="openai",
            model="gpt-6.2-astra",
            pool_id="oauth",
            tool_calls=[{
                "style": "dynamic",
                "call_id": mod_read_call,
                "name": "gx_read_artifact",
                "arguments": {"ref": rep_art["artifact_ref"]},
                "output": json.dumps({"artifact_ref": rep_art["artifact_ref"], "eof": True}),
            }],
            custom_path=oauth_custom_path,
        )

        # Populate DB native call tables matching the rollout tool calls
        for th_c, tu_c, cid_c in ((lead_thread, lead_turn, lead_read_call), (mod_thread, mod_turn, mod_read_call)):
            self.conn.execute(
                "INSERT INTO p0_v6_native_calls(thread_id,call_id,turn_id,request_json) VALUES(?,?,?,?)",
                (th_c, cid_c, tu_c, _canonical_json({"arguments": {"ref": rep_art["artifact_ref"]}, "callId": cid_c})),
            )
            self.conn.execute(
                "INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                (th_c, cid_c, tu_c, "sha", _canonical_json({"artifact_ref": rep_art["artifact_ref"], "ok": True})),
            )

        # Populate full 4-fact penetrating handoff rows
        self.conn.execute(
            "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,actor_id,pool_id,thread_id,turn_id,task_id,artifact_ref,artifact_sha256,read_scope,at) "
            "VALUES(?,?,?,'summary_delivered','sd:1','lead',?,'kimi',?,?,?,?,?,'summary','2026-11-30T00:05:00Z')",
            (run_id, rep_art["artifact_ref"], mod_id, lead_thread, lead_thread, lead_turn, lead_task, rep_art["artifact_ref"], rep_art["sha256"]),
        )
        self.conn.execute(
            "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,actor_id,pool_id,thread_id,turn_id,task_id,call_id,artifact_ref,artifact_sha256,read_scope,page_range_json,at) "
            "VALUES(?,?,?,'explicit_body_read','ebr:lead','lead',?,'kimi',?,?,?,?,?,?,'full','{\"offset\":0,\"eof\":true}','2026-11-30T00:05:01Z')",
            (run_id, rep_art["artifact_ref"], mod_id, lead_thread, lead_thread, lead_turn, lead_task, lead_read_call, rep_art["artifact_ref"], rep_art["sha256"]),
        )
        self.conn.execute(
            "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,actor_id,pool_id,thread_id,turn_id,task_id,call_id,artifact_ref,artifact_sha256,read_scope,page_range_json,at) "
            "VALUES(?,?,?,'explicit_body_read','ebr:mod','module',?,'oauth',?,?,?,?,?,?,'full','{\"offset\":0,\"eof\":true}','2026-11-30T00:05:02Z')",
            (run_id, rep_art["artifact_ref"], mod_id, mod_thread, mod_thread, mod_turn, mod_task, mod_read_call, rep_art["artifact_ref"], rep_art["sha256"]),
        )
        self.conn.execute(
            "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,actor_id,pool_id,thread_id,turn_id,task_id,decision_ref,artifact_ref,artifact_sha256,at) "
            "VALUES(?,?,?,'decision_cited','dc:1','lead',?,'kimi',?,?,?,?,?,?,'2026-11-30T00:05:03Z')",
            (run_id, rep_art["artifact_ref"], mod_id, lead_thread, lead_thread, lead_turn, lead_task, dec_art["artifact_ref"], rep_art["artifact_ref"], rep_art["sha256"]),
        )
        if jid_s2 is not None:
            self.conn.execute(
                "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,decision_ref,artifact_ref,artifact_sha256,action_kind,action_ref,at) "
                "VALUES(?,?,?,'action_materialized','am:job','lead',?,?,?,'job_admitted',?,'2026-11-30T00:05:04Z')",
                (run_id, rep_art["artifact_ref"], mod_id, dec_art["artifact_ref"], rep_art["artifact_ref"], rep_art["sha256"], jid_s2),
            )
        self.conn.execute(
            "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,decision_ref,artifact_ref,artifact_sha256,action_kind,action_ref,at) "
            "VALUES(?,?,?,'action_materialized','am:stop','lead',?,?,?,'decision_stop',?,'2026-11-30T00:05:05Z')",
            (run_id, rep_art["artifact_ref"], mod_id, dec_art["artifact_ref"], rep_art["artifact_ref"], rep_art["sha256"], run_id),
        )

        self.conn.commit()
        return {
            "run_id": run_id,
            "ts_art": ts_art,
            "ec_art": ec_art,
            "s1_pass_cif": s1_pass_cif,
            "jid_s1": jid_s1,
            "jid_s2": jid_s2,
            "s2_cohort": s2_cohort,
            "rep_art": rep_art,
            "dec_art": dec_art,
            "mod_id": mod_id,
            "lead_task": lead_task,
            "mod_task": mod_task,
            "lead_thread": lead_thread,
            "lead_turn": lead_turn,
            "mod_thread": mod_thread,
            "mod_turn": mod_turn,
            "lead_rollout": lead_rollout,
            "mod_rollout": mod_rollout,
        }

    def add_stage2_job(
        self,
        run_id: str,
        *,
        input_cif_art: dict[str, Any],
        ts_art: dict[str, Any],
        ec_art: dict[str, Any] | None,
        binder_seq: str,
        rot_z_deg: float = 180.0,
        pose_required: bool = False,
        site_required: bool = True,
        max_pose_rmsd: float = 5.0,
        tamper_downstream_req_dims: list[str] | None = None,
        override_overall_verdict: str | None = None,
        branch_id: str = "branch_main",
        candidate_id: str = "boltz2-000",
    ) -> tuple[str, dict[str, Any]]:
        jid_s2 = self._next_id("gxj_s2")
        s2_cif_txt = _make_complex_mmcif(
            binder_seq,
            closure_bond_A=1.32,
            include_struct_conn=True,
            forbidden_dist_A=12.0,
            hotspot_dist_A=3.2,
            binder_rot_z_deg=rot_z_deg,
        )
        s2_cif = self.write_artifact(
            run_id, rel_path="files/refolded-complex.cif", content=s2_cif_txt, kind="mmcif_structure", job_id=jid_s2
        )
        s2_log = self.write_artifact(
            run_id, rel_path="files/upstream-run.log", content="# boltz2 ok\n", kind="upstream_log", job_id=jid_s2
        )

        # Compute exact raw Kabsch pose RMSD & forbidden/hotspot distances using independent parser
        in_ch, _ = auditor.parse_mmcif(input_cif_art["path"])
        rf_ch, _ = auditor.parse_mmcif(s2_cif["path"])
        in_t_ca = [r["atoms"]["CA"] for r in in_ch["A"]]
        rf_t_ca = [r["atoms"]["CA"] for r in rf_ch["A"]]
        in_b_ca = [r["atoms"]["CA"] for r in in_ch["B"]]
        rf_b_ca = [r["atoms"]["CA"] for r in rf_ch["B"]]
        tr_t = auditor.kabsch_transform_raw(rf_t_ca, in_t_ca)
        assert tr_t is not None
        pose_rmsd = auditor.rmsd_raw(auditor.apply_rigid_transform(rf_b_ca, *tr_t), in_b_ca)
        assert pose_rmsd is not None
        b_pts = [pt for r in rf_ch["B"] for pt in r["heavy"]]
        forb_d = auditor.min_dist_pts_raw(b_pts, next(r for r in rf_ch["A"] if r["auth_seq_id"] == 160)["heavy"])
        hot_d = auditor.min_dist_pts_raw(b_pts, next(r for r in rf_ch["A"] if r["auth_seq_id"] == 10)["heavy"])
        assert forb_d is not None and hot_d is not None

        pose_v = "PASS" if pose_rmsd <= max_pose_rmsd else "FAIL"
        site_v = ("PASS" if hot_d <= 4.0 else "FAIL") if site_required else "N/A"
        req_dims = ["geometry"]
        if site_required:
            req_dims.append("site_contact")
        if pose_required:
            req_dims.append("pose_preservation")
        reported_req_dims = list(tamper_downstream_req_dims) if tamper_downstream_req_dims is not None else list(req_dims)

        dim_map = {"geometry": "PASS", "site_contact": site_v, "pose_preservation": pose_v}
        if override_overall_verdict is not None:
            overall_v = override_overall_verdict
        else:
            overall_v = "REJECTED" if any(dim_map[d] == "FAIL" for d in reported_req_dims if d in dim_map) else "PROMOTABLE"
        passed_all = (overall_v == "PROMOTABLE")
        rej_reasons = [] if passed_all else [f"pose_rmsd={pose_rmsd:.3f} > {max_pose_rmsd}"]

        ckey = auditor.canonical_entity_key_for(binder_seq)
        verdicts = {
            "geometry_verdict": "PASS",
            "site_contact_verdict": site_v,
            "pose_preservation_verdict": pose_v,
            "confidence_gate_verdict": "N/A",
            "overall_verdict": overall_v,
            "passed_all": passed_all,
            "applicable_scope": "complex_site_and_pose" if pose_required else "complex_site_targeted",
            "required_dimensions": reported_req_dims,
            "rejection_reasons": rej_reasons,
            "insufficient_evidence_reasons": [],
        }
        raw_meas = {
            "closure_bond_length_angstrom": 1.32,
            "min_forbidden_clearance_angstrom": forb_d,
            "hotspot_coverage_fraction": 1.0 if hot_d <= 4.0 else 0.0,
            "complex_binder_pose_rmsd_angstrom": pose_rmsd,
            "binder_backbone_rmsd_angstrom": 0.0,
        }
        s2_cohort = self.write_artifact(
            run_id,
            rel_path="files/candidate-cohort.json",
            content=json.dumps({
                "schema": "gx.candidate_cohort/2",
                "cohort_id": f"b2-{jid_s2}",
                "target_id": "test_target_v21",
                "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@2"},
                "candidates": [{
                    "candidate_id": candidate_id,
                    "chemistry": "head_to_tail_amide",
                    "sequence": binder_seq,
                    "length": len(binder_seq),
                    "canonical_entity_key": ckey,
                    "closure": {"declared_connections": 1, "bond_length_in_range": True, "bond_length_angstrom": 1.32, "accepted_range_angstrom": [1.28, 1.38]},
                    "topology_evidence": _make_v2_topology_evidence(1.32, raw_present=False, gx_appended=True),
                    "verdicts": verdicts,
                    "raw_measurements": raw_meas,
                    "structure": {"artifact_ref": "refolded-complex.cif", "format": "mmcif", "sha256": s2_cif["sha256"]},
                    "scores": [],
                    "filters": [
                        {"filter": "post_refold_closure", "passed": True},
                        {"filter": "post_refold_intra_ring_clash", "passed": True},
                        {"filter": "post_refold_forbidden_clearance", "passed": True},
                        {"filter": "site_contact_gate", "passed": True},
                        {"filter": "pose_preservation_gate", "passed": (pose_v == "PASS") if pose_required else True},
                    ],
                }],
                "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1 if passed_all else 0, "stage_counts": []},
            }, indent=2),
            kind="gx_candidate_cohort",
            job_id=jid_s2,
        )
        s2_metrics = self.write_artifact(
            run_id,
            rel_path="files/interface-metrics.json",
            content=json.dumps({
                "schema": "gx.macrocycle-cofold-eval/2",
                "refolded_complex_sha256": s2_cif["sha256"],
                "verdicts": verdicts,
                "raw_measurements": raw_meas,
            }, indent=2),
            kind="json_report",
            job_id=jid_s2,
        )
        inputs = [{"role": "structure", **input_cif_art}, {"role": "target_spec", **ts_art}]
        if ec_art is not None:
            inputs.append({"role": "evaluation_criteria", **ec_art})
        self.add_job(
            run_id,
            job_id=jid_s2,
            capability_id="macrocycle-boltz2-cofold-eval",
            capability_version="2",
            inputs=inputs,
            output_declarations=[
                {"name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True},
                {"name": "refolded-complex.cif", "kind": "file:mmcif_structure", "required": True},
                {"name": "interface-metrics.json", "kind": "file:json_report", "required": True},
                {"name": "upstream-run.log", "kind": "file:upstream_log", "required": True},
            ],
            outputs=[s2_cohort, s2_cif, s2_metrics, s2_log],
            parameters={
                "forbidden_clearance_angstrom": -1.0,
                "max_pose_rmsd_angstrom": -1.0,
                "require_pose_preservation": "inherit",
                "require_site_contact": "inherit",
                "hotspot_contact_cutoff": 4.0,
            },
            branch_id=branch_id,
        )
        return jid_s2, s2_cohort


class RepairV21Gate11AndBundleTests(unittest.TestCase):
    # ------------------------------------------------------------------- AST pure stdlib check (both auditor & exporter)
    def test_ast_pure_stdlib_auditor_and_exporter(self) -> None:
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        for script_path in (AUDITOR_PATH, EXPORTER_PATH):
            source = script_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(script_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn("gx_core", alias.name)
                        self.assertNotIn("plugins", alias.name)
                        self.assertIn(top, stdlib, f"Non-stdlib import {alias.name!r} in {script_path.name}")
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, f"Relative import forbidden in {script_path.name}")
                    mod = node.module or ""
                    top = mod.split(".", 1)[0]
                    self.assertNotIn("gx_core", mod)
                    self.assertNotIn("plugins", mod)
                    self.assertIn(top, stdlib, f"Non-stdlib import from {mod!r} in {script_path.name}")
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "__import__":
                        self.fail(f"Dynamic __import__ forbidden in {script_path.name}")

    # ------------------------------------------------------------------- Requirement 1a: Diagnostic pose FAIL -> PROMOTABLE passes!
    def test_req1_diagnostic_pose_fail_promotable_passes_strict_and_embedded_fallback(self) -> None:
        # Case 1: Standalone gx.evaluation_criteria/1 with pose_preservation.required=False & real pose_rmsd ~14A > 5A -> PROMOTABLE!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_diag_pose"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run(
                    "gxr_diag_pose",
                    pose_required=False,
                    site_required=True,
                    max_pose_rmsd=5.0,
                    stage2_rot_z_deg=180.0,  # Exact 14.0 A complex pose RMSD > 5.0 A, yet hotspot=3.2A & forb=12.0A!
                    pass_standalone_ec=True,
                )
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res["passed"], f"Diagnostic pose FAIL with PROMOTABLE must PASS: {res['errors']}")
            self.assertEqual(res["strict_v2_verdict"], "PASS")
            s2_sa = next(s for s in res["checks"]["structures"] if s["file"] == "refolded-complex.cif")
            self.assertEqual(s2_sa["verdict"], "PASSED_STAGE2")
            self.assertFalse(s2_sa["pose_required"])
            self.assertTrue(s2_sa["site_required"])
            self.assertGreater(s2_sa["complex_binder_pose_rmsd_raw_A"], 10.0)
            self.assertEqual(s2_sa["criteria_source"], "evaluation_criteria_artifact")
            self.assertEqual(res["candidate_summary"]["promotable"], 1)

        # Case 2: Embedded gx.target_spec/2.evaluation_criteria fallback (no standalone evaluation_criteria input)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_embed_ec"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run(
                    "gxr_embed_ec",
                    pose_required=False,
                    site_required=True,
                    max_pose_rmsd=5.0,
                    stage2_rot_z_deg=180.0,
                    pass_standalone_ec=False,
                )
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res["passed"], f"Embedded target_spec/2 EvaluationCriteria fallback must PASS: {res['errors']}")
            s2_sa = next(s for s in res["checks"]["structures"] if s["file"] == "refolded-complex.cif")
            self.assertEqual(s2_sa["criteria_source"], "target_spec.evaluation_criteria")

    # ------------------------------------------------------------------- Requirement 1b: Tampered required_dimensions FAILS!
    def test_req1_tampered_downstream_required_dimensions_fails(self) -> None:
        # Frozen EvaluationCriteria requires pose_preservation=True; candidate has 14A pose RMSD;
        # downstream lies and drops pose_preservation from required_dimensions to claim PROMOTABLE -> MUST FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_tamper_req"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run(
                    "gxr_tamper_req",
                    pose_required=True,
                    site_required=True,
                    max_pose_rmsd=5.0,
                    stage2_rot_z_deg=180.0,
                    tamper_downstream_req_dims=["geometry", "site_contact"],
                )
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res["passed"])
            self.assertTrue(
                any("contradicts frozen EvaluationCriteria required_dimensions" in e for e in res["errors"]),
                f"Expected frozen required_dimensions contradiction error, got: {res['errors']}",
            )
            self.assertTrue(
                any("raw pose RMSD" in e for e in res["errors"]),
                f"Expected raw pose RMSD failure too, got: {res['errors']}",
            )

    # ------------------------------------------------------------------- Requirement 1c: Stage-1 @3 + candidate_cohort/3 + inherited gx_added_annotation
    def test_req1_stage1_v3_cohort3_inherited_gx_annotation_and_chem_geom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_v3_pass"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run(
                    "gxr_v3_pass",
                    stage1_version="3",
                    stage1_inherited_gx_ann=True,
                    stage1_chem_geom_checks={"passed": True, "verdict": "PASS", "omega_cis_count": 0},
                )
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res["passed"], f"Stage-1 @3 with inherited gx_added_annotation must PASS: {res['errors']}")
            s1_sa = next(s for s in res["checks"]["structures"] if s["file"] == "passing-candidate.cif")
            self.assertTrue(s1_sa["topology_evidence_verified"])
            self.assertTrue(s1_sa["chemical_geometry_checks_present"])
            s1_eval = next(e for e in res["checks"]["candidate_breakdown"]["evaluation_records"] if e["stage"] == "stage1")
            self.assertEqual(s1_eval["evaluation_id"], "eval_s1_gxr_v3_pass")
            self.assertTrue(str(s1_eval["parent_cohort_artifact_ref"]).startswith("gxa_"))

        # Honest Stage-1 @3 rejection due to failed chemical_geometry_checks -> PASS!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_v3_rej"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run(
                    "gxr_v3_rej",
                    stage1_version="3",
                    stage1_inherited_gx_ann=True,
                    stage1_chem_geom_checks={"passed": False, "verdict": "FAIL", "reason": "invalid_chirality"},
                )
            finally:
                b.close()

            res_rej = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res_rej["passed"], f"Honest Stage-1 @3 chemical_geometry rejection must PASS: {res_rej['errors']}")

    # ------------------------------------------------------------------- Requirement 5: Decoupled unique_molecules vs evaluation_records
    def test_req5_same_canonical_molecule_evaluated_twice_no_overwrite(self) -> None:
        seq = "TVTVNGVTVRTPTG"
        seq_rot = "GTVTVNGVTVRTPT"  # Cyclic rotation -> IDENTICAL Duval canonical key!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_divergent"
            b = V21RunBuilder(state)
            try:
                info = b.build_production_v2_run(
                    "gxr_divergent",
                    binder_seq=seq,
                    pose_required=False,  # Stage-2 Eval 1 -> PROMOTABLE (pose_rmsd=14A is diagnostic)
                    site_required=True,
                    max_pose_rmsd=5.0,
                    stage2_rot_z_deg=180.0,
                )
                # Freeze a stricter standalone EvaluationCriteria requiring pose_preservation <= 5.0 A!
                strict_ec_doc = {
                    "schema": "gx.evaluation_criteria/1",
                    "target_id": "test_target_v21",
                    "hotspot_origin": "pi_specified",
                    "criteria_version": "1.2.0",
                    "frozen_at_goal_version": 1,
                    "frozen_at_branch_revision": "1",
                    "target_spec_sha256": info["ts_art"]["sha256"],
                    "applicable_scope": "complex_site_and_pose",
                    "dimensions": {
                        "geometry": {"required": True, "bond_range_angstrom": [1.28, 1.38], "min_clash_angstrom": 2.0, "forbidden_clearance_angstrom": 4.0},
                        "site_contact": {"required": True, "hotspot_origin": "pi_specified", "contact_cutoff_angstrom": 4.0, "min_hotspot_hits": 1, "min_hotspot_coverage": 0.0},
                        "pose_preservation": {"required": True, "max_pose_rmsd_angstrom": 5.0},
                    },
                    "confidence_gates": [],
                }
                strict_ec_art = b.write_artifact(
                    "gxr_divergent",
                    rel_path="criteria/strict-evaluation-criteria.json",
                    content=json.dumps(strict_ec_doc, indent=2),
                    kind="gx_evaluation_criteria",
                    origin="HOST_PUT",
                )
                b.add_stage2_job(
                    "gxr_divergent",
                    input_cif_art=info["s1_pass_cif"],
                    ts_art=info["ts_art"],
                    ec_art=strict_ec_art,
                    binder_seq=seq_rot,  # Same canonical molecule via cyclic rotation!
                    rot_z_deg=180.0,     # Fails pose_preservation (14 A > 5 A) -> REJECTED!
                    pose_required=True,
                    site_required=True,
                    max_pose_rmsd=5.0,
                    branch_id="branch_strict_pose",
                    candidate_id="boltz2-strict-001",
                )
                b.conn.commit()
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res["passed"], f"Divergent dual-evaluation run should PASS strict audit: {res['errors']}")

            cb = res["checks"]["candidate_breakdown"]
            cs = res["candidate_summary"]

            # Decoupled evaluation_records: 1 Stage-1 + 2 distinct Stage-2 evaluations!
            self.assertEqual(len(cb["evaluation_records"]), 3)
            self.assertEqual(len(cs["evaluation_records"]), 3)
            s2_evals = [e for e in cb["evaluation_records"] if e["stage"] == "stage2"]
            self.assertEqual(len(s2_evals), 2)
            self.assertEqual(len({e["evaluation_id"] for e in s2_evals}), 2)
            self.assertEqual(sorted(e["disposition"] for e in s2_evals), ["PROMOTABLE", "REJECTED"])

            # evaluation_counts reflects BOTH Stage-2 outcomes (promotable=1, rejected=1)
            ecounts = cs["evaluation_counts"]
            self.assertEqual(ecounts["promotable"], 1)
            self.assertEqual(ecounts["rejected"], 1)
            self.assertEqual(ecounts["stage1_passed"], 1)
            self.assertEqual(ecounts["stage2_total"], 2)
            self.assertEqual(ecounts["divergent_molecules"], 1)

            # unique_molecules preserves 1 Duval molecule with BOTH Stage-2 evaluation_ids & dispositions!
            self.assertEqual(len(cb["unique_molecules"]), 1)
            mol = cb["unique_molecules"][0]
            self.assertEqual(mol["canonical_entity_key"], auditor.canonical_entity_key_for(seq))
            self.assertEqual(len(mol["stage2_evaluation_ids"]), 2)
            self.assertEqual(mol["distinct_stage2_verdicts"], ["PROMOTABLE", "REJECTED"])
            self.assertTrue(mol["has_divergent_evaluations"])
            self.assertIn("PROMOTABLE", mol["all_dispositions"])
            self.assertIn("REJECTED", mol["all_dispositions"])
            self.assertEqual(len(mol["evaluation_verdicts_by_id"]), 3)

            # Each attempt keeps its verdict; the unresolved molecule occupies only the divergent bucket.
            self.assertEqual(cb["counts"]["promotable"], 0)
            self.assertEqual(cb["counts"]["divergent"], 1)
            divergent = cb["divergent"][0]
            self.assertTrue(divergent["has_divergent_evaluations"])
            self.assertEqual(divergent["distinct_stage2_verdicts"], ["PROMOTABLE", "REJECTED"])
            self.assertEqual(len(divergent["evaluation_ids"]), 3)

    # ------------------------------------------------------------------- Requirement 2: Export redaction, WAL folding, offline strict-bundle isolation
    def test_req2_export_bundle_redaction_offline_replay_and_strict_isolation_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            src_state = tmp_p / "src_state"
            external_oauth_dir = tmp_p / "external_host_codex_gx" / "sessions"
            b = V21RunBuilder(src_state, wal_mode=True)
            try:
                info = b.build_production_v2_run(
                    "gxr_export_test",
                    external_oauth_rollout_dir=external_oauth_dir,
                    inject_secrets_in_rollout=True,
                )
            finally:
                b.close()

            # 1) Auditing source state directly with --strict-bundle MUST FAIL closed because OAuth rollout is external!
            res_blocked = auditor.audit_state(src_state, require_complete=True, strict_bundle=True)
            self.assertFalse(res_blocked["passed"])
            self.assertTrue(res_blocked["checks"]["strict_bundle_isolation"]["enforced"])
            self.assertFalse(res_blocked["checks"]["strict_bundle_isolation"]["host_global_paths_searched"])
            self.assertGreaterEqual(res_blocked["turns_reconciliation"]["counts"]["missing"], 1)

            # 2) Export portable replay bundle (including --tar-gz)
            out_bundle = tmp_p / "exported_bundle"
            tar_archive = tmp_p / "exported_bundle.tar.gz"
            manifest = exporter.export_run_audit_bundle(
                src_state, "gxr_export_test", out_bundle, tar_gz=tar_archive
            )
            self.assertEqual(manifest["schema"], "gx.portable_replay_bundle/1")
            self.assertEqual(manifest["run_id"], "gxr_export_test")
            self.assertTrue(manifest["redaction_applied"])
            self.assertGreaterEqual(manifest["redaction_hits_count"], 10)
            self.assertEqual(manifest["rollout_count"], 2)
            self.assertFalse((out_bundle / "gx.db-wal").exists())
            self.assertFalse((out_bundle / "gx.db-shm").exists())

            # 3) Verify ZERO secrets remain anywhere in exported rollouts while valid JSONL & SHA-256 preserved!
            forbidden_substrings = (
                "FAKE_SECRET_KEY",
                "sk-live1234567890",
                "ghp_1234567890",
                "github_pat_11ABCDEFG",
                "ms_secret_99887766",
                "kimi_secret_55443322",
                "oa_secret_11223344",
                "tok_access_secret",
                "tok_refresh_secret",
                "super_secret_bearer_token",
                "my.secret.bearer.token",
                "secret_cookie_value_xyz",
                "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            )
            found_sha = False
            for r_entry in manifest["rollouts"]:
                rp = out_bundle / r_entry["rel_path"]
                txt = rp.read_text(encoding="utf-8")
                for secret in forbidden_substrings:
                    self.assertNotIn(secret, txt, f"Secret {secret!r} leaked into exported {rp.name}")
                if info["rep_art"]["sha256"] in txt:
                    found_sha = True
                for line in txt.splitlines():
                    if line.strip():
                        json.loads(line)  # Must remain 100% valid JSONL
            self.assertTrue(found_sha, "64-hex SHA-256 digest should be preserved across redaction")

            # 4) Delete the source workspace & external OAuth dir completely; extract tarball into isolated dir and audit 100% offline!
            shutil.rmtree(src_state)
            shutil.rmtree(external_oauth_dir.parent)
            isolated = tmp_p / "offline_isolated_replay"
            isolated.mkdir()
            with tarfile.open(tar_archive, "r:gz") as tf:
                tf.extractall(isolated)

            res_offline = auditor.audit_state(
                isolated,
                run_id="gxr_export_test",
                require_complete=True,
                require_v2=True,
                strict_bundle=True,
            )
            self.assertTrue(res_offline["passed"], f"Offline replay bundle audit failed: {res_offline['errors']}")
            self.assertEqual(res_offline["strict_v2_verdict"], "PASS")
            self.assertTrue(res_offline["checks"]["strict_bundle_isolation"]["enforced"])
            self.assertTrue(res_offline["checks"]["strict_bundle_isolation"]["bundle_manifest_present"])
            self.assertFalse(res_offline["checks"]["strict_bundle_isolation"]["host_global_paths_searched"])

    # ------------------------------------------------------------------- Requirement 3: Artifact classification (auxiliary vs stray unregistered)
    def test_req3_artifact_classification_auxiliary_and_stray_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_art_cls"
            b = V21RunBuilder(state)
            try:
                info = b.build_production_v2_run("gxr_art_cls")
                # Add legitimate GX auxiliary artifacts across multiple categories
                mc_art = b.write_artifact(
                    "gxr_art_cls",
                    rel_path="method1.json",
                    content=json.dumps({"method": "boltz2"}),
                    kind="v62_public_method_spec",
                    namespace="gxr_art_cls/science/method-cards",
                    origin="BACKEND",
                )
                b.conn.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,payload_json) VALUES(?,'2026-11-30T00:00:00Z','artifact.published','backend','artifact',?,'{}')",
                    ("gxr_art_cls", mc_art["artifact_ref"]),
                )
                brief_art = b.write_artifact(
                    "gxr_art_cls",
                    rel_path="brief/page1.md",
                    content="# Brief section\n",
                    kind="brief_section",
                    task_id=info["lead_task"],
                    namespace=f"gxr_art_cls/put/{info['lead_task']}",
                    origin="BACKEND",
                )
                b.conn.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,payload_json) VALUES(?,'2026-11-30T00:00:00Z','artifact.published','backend','artifact',?,'{}')",
                    ("gxr_art_cls", brief_art["artifact_ref"]),
                )
                ext_art = b.write_artifact(
                    "gxr_art_cls",
                    rel_path="ext1.json",
                    content=json.dumps({"quote": "verified"}),
                    kind="v62_source_extraction",
                    task_id=info["lead_task"],
                    namespace="gxr_art_cls/source-evidence",
                    origin="BACKEND",
                )
                b.conn.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,payload_json) VALUES(?,'2026-11-30T00:00:00Z','v62.source.extracted','backend','artifact',?,'{}')",
                    ("gxr_art_cls", ext_art["artifact_ref"]),
                )
                b.conn.commit()
            finally:
                b.close()

            res_ok = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res_ok["passed"], f"Legitimate auxiliary artifacts should PASS: {res_ok['errors']}")
            cls = res_ok["checks"]["artifact_classification"]
            self.assertEqual(cls["counts"]["unregistered_or_unexpected"], 0)
            self.assertEqual(cls["counts"]["declared_optional_or_auxiliary"], 4)  # run_input + method_card + brief_section + source_extraction
            aux_cats = {a["category"] for a in cls["declared_optional_or_auxiliary"]}
            self.assertEqual(aux_cats, {"run_input", "v62_public_method_spec", "brief_section", "v62_source_extraction"})
            for aux in cls["declared_optional_or_auxiliary"]:
                self.assertTrue(aux["upstream_declaration"])
                self.assertEqual(len(aux["sha256"]), 64)
            # Also present inside artifacts_reconciliation
            self.assertEqual(res_ok["artifacts_reconciliation"]["artifact_classification"]["counts"], cls["counts"])

            # Inject a stray undeclared non-job artifact -> MUST FAIL in unregistered_or_unexpected!
            conn = sqlite3.connect(state / "gx.db")
            try:
                stray_p = state / "artifacts" / "gxr_art_cls" / "mystery" / "stray.json"
                stray_p.parent.mkdir(parents=True, exist_ok=True)
                stray_raw = b'{"rogue": true}\n'
                stray_p.write_bytes(stray_raw)
                conn.execute(
                    "INSERT INTO artifacts(artifact_ref,run_id,kind,namespace,rel_path,bytes,sha256,origin,published,created_at) "
                    "VALUES('gxa_rogue_999','gxr_art_cls','json_report','gxr_art_cls/mystery','stray.json',?,?,'HOST_PUT',1,'2026-11-30T00:00:00Z')",
                    (len(stray_raw), _sha256_bytes(stray_raw)),
                )
                conn.commit()
            finally:
                conn.close()

            res_stray = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res_stray["passed"])
            self.assertEqual(res_stray["checks"]["artifact_classification"]["counts"]["unregistered_or_unexpected"], 1)
            self.assertEqual(res_stray["checks"]["artifact_classification"]["unregistered_or_unexpected"][0]["artifact_ref"], "gxa_rogue_999")

    # ------------------------------------------------------------------- Requirement 4: Penetrating handoff facts + negative tamper tests
    def test_req4_penetrating_handoff_facts_trace_and_tamper_detection(self) -> None:
        # Baseline verifies trace table cleanly
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_hf_ok"
            b = V21RunBuilder(state)
            try:
                info = b.build_production_v2_run("gxr_hf_ok")
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertTrue(res["passed"], f"Baseline penetrating handoff failed: {res['errors']}")
            trace = res["checks"]["handoff_trace_table"]
            self.assertEqual(len(trace), 1)
            tr0 = trace[0]
            self.assertEqual(tr0["report_ref"], info["rep_art"]["artifact_ref"])
            self.assertEqual(tr0["summary_delivered_count"], 1)
            self.assertEqual(len(tr0["reviewers"]), 2)
            self.assertTrue(all(r["receipt_verified"] for r in tr0["reviewers"]))
            self.assertEqual({r["actor_kind"] for r in tr0["reviewers"]}, {"lead", "module"})
            self.assertEqual(tr0["cited_decisions"], [info["dec_art"]["artifact_ref"]])
            self.assertEqual(len(tr0["materialized_actions"]), 2)
            self.assertTrue(all(a["verified"] for a in tr0["materialized_actions"]))
            self.assertEqual(tr0["disposition"], "ACTION_MATERIALIZED")

        # Tamper 4a: Fabricated decision_cited (decision does NOT cite report_ref or artifact_ref) -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_hf_fab_dec"
            b = V21RunBuilder(state)
            try:
                info = b.build_production_v2_run("gxr_hf_fab")
                b.conn.execute(
                    "UPDATE v6_decisions SET request_json=? WHERE decision_ref=?",
                    (_canonical_json({"decision": {"evidence_refs": [], "ops": [{"op": "close_run"}]}}), info["dec_art"]["artifact_ref"]),
                )
                b.conn.commit()
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res["passed"])
            self.assertTrue(any("fabricated citation" in e for e in res["errors"]), res["errors"])

        # Tamper 4b: Wrong actor_kind (module task falsely attributed to lead!) -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_hf_actor"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run("gxr_hf_actor")
                b.conn.execute(
                    "UPDATE p0_report_handoff_facts SET actor_kind='lead' WHERE fact_key='ebr:mod'"
                )
                b.conn.commit()
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res["passed"])
            self.assertTrue(any("contradicts module task" in e for e in res["errors"]), res["errors"])

        # Tamper 4c: Nonexistent action_ref on action_materialized -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_hf_action"
            b = V21RunBuilder(state)
            try:
                info = b.build_production_v2_run("gxr_hf_action")
                b.conn.execute(
                    "INSERT INTO p0_report_handoff_facts(run_id,report_ref,module_instance_id,fact_kind,fact_key,actor_kind,decision_ref,artifact_ref,artifact_sha256,action_kind,action_ref,at) "
                    "VALUES('gxr_hf_action',?,?,'action_materialized','am:fake_mod','lead',?,?,?,'module_opened','module_nonexistent_999','2026-11-30T00:06:00Z')",
                    (info["rep_art"]["artifact_ref"], info["mod_id"], info["dec_art"]["artifact_ref"], info["rep_art"]["artifact_ref"], info["rep_art"]["sha256"]),
                )
                b.conn.commit()
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res["passed"])
            self.assertTrue(any("module_nonexistent_999" in e for e in res["errors"]), res["errors"])

        # Tamper 4d: Fabricated call_id not present in raw rollout -> FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state_hf_call"
            b = V21RunBuilder(state)
            try:
                b.build_production_v2_run("gxr_hf_call")
                b.conn.execute(
                    "UPDATE p0_report_handoff_facts SET call_id='call_never_existed_in_rollout' WHERE fact_key='ebr:lead'"
                )
                b.conn.commit()
            finally:
                b.close()

            res = auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(res["passed"])
            self.assertTrue(any("not found in raw rollout" in e for e in res["errors"]), res["errors"])

    # ------------------------------------------------------------------- Live Mode A portable bundle replay verification
    def test_live_mode_a_portable_bundle_export_and_strict_audit(self) -> None:
        if not (LIVE_MODE_A_STATE / "gx.db").is_file():
            self.skipTest(f"Live Mode A state dir unavailable at {LIVE_MODE_A_STATE}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            bundle_dir = tmp_p / "live_bundle"
            tar_path = tmp_p / "live_bundle.tar.gz"
            proc_exp = subprocess.run(
                [
                    sys.executable, "-B", str(EXPORTER_PATH),
                    "--state", str(LIVE_MODE_A_STATE),
                    "--run-id", LIVE_MODE_A_RUN_ID,
                    "--out", str(bundle_dir),
                    "--tar-gz", str(tar_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_exp.returncode, 0, proc_exp.stdout + proc_exp.stderr)
            manifest = json.loads(proc_exp.stdout)
            self.assertEqual(manifest["schema"], "gx.portable_replay_bundle/1")
            self.assertEqual(manifest["run_id"], LIVE_MODE_A_RUN_ID)
            self.assertEqual(manifest["artifact_count"], 81)
            self.assertEqual(manifest["rollout_count"], 26)
            self.assertTrue(manifest["redaction_applied"])

            isolated_dir = tmp_p / "isolated_live_replay"
            isolated_dir.mkdir()
            with tarfile.open(tar_path, "r:gz") as tf:
                tf.extractall(isolated_dir)

            proc_aud = subprocess.run(
                [
                    sys.executable, "-B", str(AUDITOR_PATH),
                    "--state", str(isolated_dir),
                    "--run-id", LIVE_MODE_A_RUN_ID,
                    "--expected-mode", "mode-a",
                    "--require-complete",
                    "--require-v2",
                    "--strict-bundle",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_aud.returncode, 0, proc_aud.stdout + proc_aud.stderr)
            rep = json.loads(proc_aud.stdout)
            self.assertTrue(rep["passed"], f"Live Mode A bundle errors: {rep['errors']}")
            self.assertEqual(rep["strict_v2_verdict"], "PASS")
            self.assertEqual(
                rep["checks"]["artifact_classification"]["counts"],
                {"required_matched": 54, "declared_optional_or_auxiliary": 27, "unregistered_or_unexpected": 0},
            )
            self.assertEqual(rep["checks"]["lineage"]["handoff_facts_checked"], 63)
            self.assertEqual(rep["checks"]["lineage"]["handoff_facts_verified"], 63)
            self.assertEqual(len(rep["checks"]["handoff_trace_table"]), 3)
            self.assertTrue(rep["checks"]["strict_bundle_isolation"]["enforced"])
            self.assertFalse(rep["checks"]["strict_bundle_isolation"]["host_global_paths_searched"])
            self.assertTrue(rep["checks"]["strict_bundle_isolation"]["bundle_manifest_present"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
