"""GX Phase 1C comprehensive 12-group production-entrypoint acceptance test suite.

Exercises all 12 counterexample groups + positive controls + cross-task & overhead controls
through real production entrypoints (`validate/bind`, `JobService._settle`, `v6_jobs`,
`research_joins`, `v6_native`, `v6_decisions.close_run`, `research_report.export`),
using 100% portable in-repo fixtures (`gx-h/tests/fixtures/phase1_portable/`) with 0 GPU jobs.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
PORTABLE = GX_H / "tests/fixtures/phase1_portable"
CONTROLS_DIR = (
    PORTABLE / "cyclic_closure_controls"
    if os.environ.get("GX_PORTABLE_FIXTURES_ONLY") == "1"
    or not (GX_H / "var/science-data/cyclic-closure-controls/cpsea_head_tail_4djs.cif.gz").is_file()
    else GX_H / "var/science-data/cyclic-closure-controls"
)
for _p in (str(ROOT), str(GX_H)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gx_struct_math as sm
from gx_core import contracts, native_release
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, registry, storage
from gx_core.context import Ctx, Principal
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid
from gx_core.jobs import runner as runner_mod
from gx_core.jobs.service import JobService
from gx_core.p0 import (
    consumption_gate,
    cross_run_rsi,
    design_charter,
    evidence_audit_closeout,
    research_joins,
    research_report,
    schema as p0_schema,
    sci_verification,
    upgrade_flags,
    v6_jobs,
    version_routing,
)
from gx_core.persistence import store
from acceptance.v622.test_close import CloseStudy, SurveyedStudy

SELFTEST_MANIFEST = GX_H / "adapters/local/selftest/manifests/selftest.json"

MPNN_V3_PLUGIN = GX_H / "plugins/installed/org.gx.seq-mpnn/1.2.0/plugin.py"
MPNN_V3_SCRIPT = GX_H / "plugins/installed/org.gx.seq-mpnn/1.2.0/job-scripts/mpnn_design_v3.py"
ROSETTA_V3_PLUGIN = GX_H / "plugins/installed/org.gx.biophys-filter/1.3.0/plugin.py"
ROSETTA_V3_SCRIPT = GX_H / "plugins/installed/org.gx.biophys-filter/1.3.0/job-scripts/rosetta_interface_v3.py"
APNOVO_V4_SCRIPT = GX_H / "plugins/installed/org.gx.model-apnovo/1.3.0/job-scripts/apnovo_scaffold_v4.py"
STAGE1_V7_SCRIPT = GX_H / "plugins/installed/org.gx.macrocycle-stage1-filter/1.5.0/job-scripts/stage1_filter_v7.py"
EC3_V3_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.2.0/job-scripts/eval_macrocycle_orthogonal_consensus_v3.py"
EC4_V3_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.2.0/job-scripts/eval_macrocycle_interface_developability_v3.py"
EC5_V3_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.2.0/job-scripts/eval_protein_binder_standard_v3.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _open_temp_db(tmp_dir: Path) -> tuple[sqlite3.Connection, ArtifactService]:
    os.environ["GX_STATE_DIR"] = str(tmp_dir)
    conn = store.connect(tmp_dir / "gx.db")
    store.migrate(conn)
    p0_schema.install(conn)
    return conn, ArtifactService(conn)


def _seed_run(conn: sqlite3.Connection, run_id: str, *, flags: dict | None = None) -> None:
    now = clock.now_iso()
    inp = {"inputs": {"feature_flags": flags or {}, "p0_spec": {"feature_flags": flags or {}}}}
    with store.transaction(conn, transaction_owner="Test1C", operation="seed_run", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, "
            "inputs_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, "proj_1c", "Phase 1C test run", "ACTIVE", "research", "6.2.4", json.dumps(inp), now, now),
        )


def _open_fresh_study(
    test_case: unittest.TestCase,
    *,
    run_key: str,
    goal: str,
    input_files: list[dict] | None = None,
    feature_flags: dict | None = None,
    extra_spec: dict | None = None,
) -> tuple[SurveyedStudy, Path]:
    work = Path(test_case.enterContext(tempfile.TemporaryDirectory(prefix="gx-1c-study-")))
    if input_files is None:
        cif = _make_two_chain_cif(work / "complex.cif", "ACDEFGHIKL", "MNKQRSTVWY")
        ts_p = work / "target_spec.json"
        ts_p.write_text(json.dumps({
            "schema": "gx.target_spec/2",
            "target_id": "G1C_STUDY",
            "hotspot_origin": "researcher_explicit",
            "screening": {"decision": "permitted", "owner": "offline_test", "basis": "Offline 1C acceptance test"},
            "entities": [
                {"chain": "A", "role": "target", "molecule": "protein", "sequence": "ACDEFGHIKL"},
                {"chain": "B", "role": "binder", "molecule": "protein", "sequence": "MNKQRSTVWY"},
            ],
            "design_constraints": {"chemistry": "head_to_tail_amide"},
        }, indent=2), encoding="utf-8")
        input_files = [{"path": str(cif), "role": "structure"}, {"path": str(ts_p), "role": "target_spec"}]
    spec = {
        "research_effort": "deep",
        "input_files": input_files,
        "budget_profile": "oauth_research",
        "run_budget": {
            "api_calls": 40, "tokens": 120000, "worker_tasks": 40,
            "cpu_seconds": 12000, "job_submissions": 15, "gpu_jobs": 2,
            "gpu_minutes": 40, "wall_hours": 4,
        },
        "workspace_budget": {
            "api_calls": 80, "tokens": 240000, "worker_tasks": 80,
            "cpu_seconds": 24000, "job_submissions": 30, "gpu_jobs": 4,
            "gpu_minutes": 80, "wall_hours": 8,
        },
        "turn_token_budget": 1000,
    }
    if extra_spec:
        spec.update(extra_spec)
    cfg = work / "grant.json"
    cfg.write_text(json.dumps(spec), encoding="utf-8")
    state_dir = work / "state"
    # Register portable environments inside official native_state BEFORE `bin/gx-p0 research`
    # attaches goal plugins, so Groups 1 and 12 work in clean portable worktrees with host env vars unset.
    with native_release.native_state(state_dir, env={}) as ns:
        pre_conn = store.open_store(ns.db_path)
        try:
            p0_schema.install(pre_conn)
            for eid in ("control-plane-python", "ligandmpnn", "gx-rfd4-proteina", "gx-rfpeptides"):
                environments.register(
                    pre_conn,
                    {"env_id": eid, "kind": "SYSTEM_BINARY", "python_executable": sys.executable, "requirements": {}},
                    actor="test1c",
                )
        finally:
            pre_conn.close()
    proc = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
            "--state", str(state_dir),
            "--run-key", run_key,
            "--goal", goal,
            "--goal-config", str(cfg),
            "--timeout", "0.001",
        ],
        env={**os.environ, "GX_CODEX_OFFLINE": "1"},
        capture_output=True, text=True, timeout=45,
    )
    test_case.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
    study = test_case.enterContext(SurveyedStudy(work, reopen=True))
    study.next_actor("run")
    if feature_flags is not None:
        raw_in = json.loads(study.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (study.run_id,)).fetchone()[0])
        raw_in.setdefault("inputs", {})["feature_flags"] = dict(feature_flags)
        with store.transaction(study.conn, transaction_owner="Test1C", operation="set_flags", run_id=study.run_id) as tx:
            tx.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(raw_in), study.run_id))
    return study, work


def _register_raw_file_capability(
    conn: sqlite3.Connection,
    *,
    capability_id: str,
    capability_version: str,
    outputs_contract: list[dict],
) -> str:
    """Register a genuine raw-file capability bundle in `registry` so real `JobService._settle` executes end-to-end."""
    cap_ver = f"{capability_id}@{capability_version}"
    row = conn.execute(
        "SELECT manifest_sha256 FROM capabilities WHERE capability_id=? AND version=?",
        (capability_id, capability_version),
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    ctx = Ctx(conn=conn, principal=Principal(subject="test1c", scope="operator"), tool="tests")
    environments.register(
        conn,
        {"env_id": "control-plane-python", "kind": "SYSTEM_BINARY", "python_executable": sys.executable},
        actor="test1c",
    )
    bundle = json.loads(SELFTEST_MANIFEST.read_text(encoding="utf-8"))
    bundle.pop("parser", None)
    bundle["entry_script"] = registry.publish_script(ctx, bundle["entry_script"])
    m = bundle["manifest"]
    m["capability_id"] = capability_id
    m["version"] = capability_version
    m["outputs"] = [
        {
            "name": o["name"],
            "kind": o["kind"] if str(o["kind"]).startswith("file:") else f"file:{o['kind']}",
            "required": bool(o.get("required", True)),
        }
        for o in outputs_contract
    ]
    cand = registry.register_candidate(ctx, bundle)
    return str(cand["manifest_sha256"])


def _run_real_job_settle(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    *,
    run_id: str,
    job_id: str,
    capability_id: str,
    capability_version: str,
    admission_inputs: list[dict],
    outputs_contract: list[dict],
    staged_files: dict[str, bytes],
) -> sqlite3.Row:
    """Populate a real staging tree and invoke production `JobService(conn)._settle(row, outcome)`."""
    manifest_sha = _register_raw_file_capability(
        conn,
        capability_id=capability_id,
        capability_version=capability_version,
        outputs_contract=outputs_contract,
    )
    store_root = Path(os.path.realpath(storage.store_dir(conn)))
    staging_rel = f"staging/{job_id}"
    staging_dir = store_root / staging_rel
    staging_dir.mkdir(parents=True, exist_ok=True)
    for fname, raw_bytes in staged_files.items():
        (staging_dir / fname).write_bytes(raw_bytes)

    now = clock.now_iso()
    in_manifest_p = store_root / f"{job_id}_in_manifest.json"
    in_manifest_p.write_text(json.dumps({"inputs": admission_inputs}), encoding="utf-8")
    in_art = _publish_file(
        conn, assets, run_id=run_id, namespace=f"{run_id}/jobs/{job_id}",
        rel_path="input_manifest.json", src=in_manifest_p, kind="input_manifest", origin="INGEST",
    )
    cap_ver = f"{capability_id}@{capability_version}"
    submit_intent = {
        "capability_id": capability_id,
        "capability_version": cap_ver,
        "manifest_sha256": manifest_sha,
        "outputs": outputs_contract,
    }
    admission = {
        "job_id": job_id,
        "run_id": run_id,
        "capability": {"id": capability_id, "version": capability_version, "sha256": manifest_sha},
        "inputs": admission_inputs,
        "outputs": outputs_contract,
    }
    with store.transaction(conn, transaction_owner="Test1C", operation="seed_real_settle_job", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
            "preflight_json, side_effect_status, timeout_seconds, staging_ref, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, run_id, capability_id, capability_version, "control-plane-python", "RUNNING",
                f"ik_{job_id}", json.dumps(submit_intent), "LOCAL_SUBPROCESS", in_art["artifact_ref"],
                "{}", "{}", "APPLIED", 60, staging_rel, now,
            ),
        )
        tx.execute(
            "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256) VALUES(?,?,?)",
            (job_id, json.dumps(admission), ids.sha256_of_obj(admission)),
        )
    js = JobService(conn, actor="test1c")
    row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    js._settle(row, {"result": runner_mod.RESULT_EXITED, "started": True, "exit_code": 0, "wall_seconds": 0.05})
    return conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()


def _seed_job_for_settle(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    *,
    run_id: str,
    job_id: str,
    capability_id: str,
    capability_version: str,
    admission_inputs: list[dict],
    outputs_contract: list[dict],
    staging_dir: Path,
    status: str = "RUNNING",
) -> None:
    now = clock.now_iso()
    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    manifest_p = staging_dir.parent / f"{job_id}_in_manifest.json"
    manifest_p.write_text(json.dumps({"inputs": admission_inputs}), encoding="utf-8")
    in_art = _publish_file(
        conn, assets, run_id=run_id, namespace=f"{run_id}/jobs/{job_id}",
        rel_path="input_manifest.json", src=manifest_p, kind="input_manifest", origin="INGEST",
    )
    submit_intent = {
        "capability_id": capability_id,
        "capability_version": capability_version,
        "outputs": outputs_contract,
    }
    admission = {
        "job_id": job_id,
        "run_id": run_id,
        "capability": f"{capability_id}@{capability_version}",
        "inputs": admission_inputs,
        "outputs": outputs_contract,
    }
    with store.transaction(conn, transaction_owner="Test1C", operation="seed_job", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
            "preflight_json, side_effect_status, timeout_seconds, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, run_id, capability_id, capability_version, "control-plane-python", status,
                f"ik_{job_id}", json.dumps(submit_intent), "LOCAL_SUBPROCESS", in_art["artifact_ref"],
                "{}", "{}", "NONE", 60, now,
            ),
        )
        tx.execute(
            "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256) VALUES(?,?,?)",
            (job_id, json.dumps(admission), ids.sha256_of_obj(admission)),
        )


def _publish_file(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    *,
    run_id: str,
    namespace: str,
    rel_path: str,
    src: Path,
    kind: str,
    origin: str = "JOB_OUTPUT",
    job_id: str | None = None,
) -> dict:
    prep = assets.stage_file(
        run_id=run_id,
        namespace=namespace,
        rel_path=rel_path,
        source_path=src,
        kind=kind,
        origin=origin,
        job_id=job_id,
    )
    with store.transaction(conn, transaction_owner="Test1C", operation="pub_art", run_id=run_id) as tx:
        pub = ArtifactService(tx).install_prepared(prep)
        ev_row = tx.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind='artifact.published' AND subject_id=? ORDER BY event_id DESC LIMIT 1",
            (run_id, pub.artifact_ref),
        ).fetchone()
        if ev_row is None:
            store.append_event(
                tx,
                run_id=run_id,
                kind="artifact.published",
                actor="test1c",
                subject_kind="artifact",
                subject_id=pub.artifact_ref,
                payload={"artifact_ref": pub.artifact_ref, "sha256": pub.sha256, "kind": kind},
            )
    return {"artifact_ref": pub.artifact_ref, "sha256": pub.sha256, "bytes": pub.bytes, "path": pub.path}


def _make_two_chain_cif(path: Path, seq_a: str = "ACDEFGHIKL", seq_b: str = "MNPQRSTVWY") -> Path:
    aa3 = {
        "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE",
        "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU",
        "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG",
        "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
    }
    lines = [
        "data_twochain",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_asym_id",
    ]
    aid = 1
    for chain_id, seq, y_off, auth_start in (("A", seq_a, 0.0, 101), ("B", seq_b, 20.0, 1)):
        for idx, ch in enumerate(seq, start=1):
            comp = aa3[ch]
            x = idx * 3.8
            auth_num = auth_start + idx - 1
            for aname, el, dx, dy, dz in (
                ("N", "N", -1.2, 0.0, 0.0),
                ("CA", "C", 0.0, 0.0, 0.0),
                ("C", "C", 1.2, 0.5, 0.0),
                ("O", "O", 1.2, 1.7, 0.0),
                ("CB", "C", 0.0, -1.0, 1.0),
            ):
                if aname == "CB" and ch == "G":
                    continue
                lines.append(
                    f"ATOM {aid} {el} {aname} {comp} {chain_id} {idx} "
                    f"{x+dx:.3f} {y_off+dy:.3f} {dz:.3f} 1.00 {auth_num} {chain_id}"
                )
                aid += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_single_chain_cif(path: Path, seq: str = "ACDEFGHIKL") -> Path:
    aa3 = {
        "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE",
        "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU",
        "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG",
        "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
    }
    lines = [
        "data_single",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_asym_id",
    ]
    aid = 1
    for idx, ch in enumerate(seq, start=1):
        comp = aa3[ch]
        x = idx * 3.8
        for aname, el, dx, dy, dz in (
            ("N", "N", -1.2, 0.0, 0.0),
            ("CA", "C", 0.0, 0.0, 0.0),
            ("C", "C", 1.2, 0.5, 0.0),
            ("O", "O", 1.2, 1.7, 0.0),
            ("CB", "C", 0.0, -1.0, 1.0),
        ):
            if aname == "CB" and ch == "G":
                continue
            lines.append(
                f"ATOM {aid} {el} {aname} {comp} A {idx} "
                f"{x+dx:.3f} {dy:.3f} {dz:.3f} 1.00 {idx} A"
            )
            aid += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_unclosed_cyclic_cif(path: Path) -> Path:
    """8-residue linear coordinates declared cyclic -> C(8)-N(1) ~ 26 A (FAIL closure!)."""
    return _make_single_chain_cif(path, "ACDEFGHK")


def _make_backbone_only_non_gly_cif(path: Path) -> Path:
    """Non-Gly residues (ALA/LEU/LYS/PHE) with sidechain atom rows completely omitted!"""
    lines = [
        "data_bbonly",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_asym_id",
    ]
    aid = 1
    for idx, comp in enumerate(("LEU", "LYS", "PHE", "ASP", "GLU", "TRP"), start=1):
        x = idx * 3.8
        for aname, el, dx, dy in (("N", "N", -1.2, 0.0), ("CA", "C", 0.0, 0.0), ("C", "C", 1.2, 0.5), ("O", "O", 1.2, 1.7)):
            lines.append(f"ATOM {aid} {el} {aname} {comp} P {idx} {x+dx:.3f} {dy:.3f} 0.000 1.00 {idx} P")
            aid += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestPhase1Commit1CProductionMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_state_dir = os.environ.get("GX_STATE_DIR")
        self._orig_charter_path = os.environ.get("GX_CHARTER_ARCHIVE_PATH")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("GX_STATE_DIR", None)
        else:
            os.environ["GX_STATE_DIR"] = self._orig_state_dir
        if self._orig_charter_path is None:
            os.environ.pop("GX_CHARTER_ARCHIVE_PATH", None)
        else:
            os.environ["GX_CHARTER_ARCHIVE_PATH"] = self._orig_charter_path

    # ==================================================================
    # Group 1: TargetSpec.number mask + pre-dispatch missing-chain block
    #          + single-chain positive control + @1 quarantine in both configs
    # ==================================================================
    def test_01_targetspec_number_mask_predispatch_reject_and_single_chain_positive(self) -> None:
        mpnn_mod = _load_mod("mpnn_v3_plugin_1c", MPNN_V3_PLUGIN)
        mpnn_script = _load_mod("mpnn_v3_script_1c", MPNN_V3_SCRIPT)

        with tempfile.TemporaryDirectory(prefix="gx-1c-g1-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c_g1"
                _seed_run(conn, rid)
                cif_2c = _make_two_chain_cif(work / "two_chain.cif", "ACDEFGHIKL", "MNKQRSTVWY")
                cif_1c = _make_single_chain_cif(work / "single_chain.cif", "ACKEFGHIKL")

                # 1A. Official TargetSpecV2 `number` + `scheme=author` on chain B position 3 ('K'), verified by Draft 2020-12 schema!
                ts_num = {
                    "schema": "gx.target_spec/2",
                    "target_id": "G1_2C",
                    "hotspot_origin": "researcher_explicit",
                    "entities": [
                        {"chain": "A", "role": "target", "molecule": "protein", "sequence": "ACDEFGHIKL"},
                        {"chain": "B", "role": "binder", "molecule": "protein", "sequence": "MNKQRSTVWY"},
                    ],
                    "design_constraints": {
                        "fixed_residues": [{"chain": "B", "number": 3, "scheme": "author", "expected_residue": "K"}],
                    },
                }
                sv_num = sci_verification.validate_science_io_document(ts_num)
                self.assertEqual(sv_num["validator"], "jsonschema.Draft202012Validator")
                self.assertTrue(sv_num["valid"], f"TargetSpecV2 schema errors: {sv_num['errors']}")
                pdb_2c = work / "two_chain.pdb"
                mpnn_script._convert_mmcif_to_pdb(cif_2c, pdb_2c)
                chains_2c = mpnn_script._chain_residues(pdb_2c)
                lengths_2c = {ch: sum(1 for _n, _ic, aa in recs if aa != "-") for ch, recs in chains_2c.items()}
                fixed_map = mpnn_script._parse_fixed_positions(ts_num, "", ["B"], lengths_2c, chains_2c)
                self.assertEqual(fixed_map, {"B": [3]})
                # Verify exit FASTA conservation check catches mutation at B:3 and passes when B:3 is conserved
                native_seqs = {ch: "".join(aa for _n, _ic, aa in recs if aa != "-") for ch, recs in chains_2c.items()}
                with self.assertRaises(mpnn_script.Refused):
                    mpnn_script.verify_mpnn_fasta_output(
                        native_hdr={"designed_chains": "['B']", "fixed_chains": "['A']"},
                        native_seq="ACDEFGHIKL/MNKQRSTVWY",
                        samples=[{"sequence": "ACDEFGHIKL/MNAQRSTVWY"}],
                        designed_chains=["B"],
                        locked_chains=["A"],
                        input_chain_seqs=native_seqs,
                        fixed_by_chain=fixed_map,
                    )
                verified_seqs = mpnn_script.verify_mpnn_fasta_output(
                    native_hdr={"designed_chains": "['B']", "fixed_chains": "['A']"},
                    native_seq="ACDEFGHIKL/MNKQRSTVWY",
                    samples=[{"sequence": "ACDEFGHIKL/AAKAAAAAAA"}],
                    designed_chains=["B"],
                    locked_chains=["A"],
                    input_chain_seqs=native_seqs,
                    fixed_by_chain=fixed_map,
                )
                self.assertEqual(verified_seqs, ["AAKAAAAAAA"])

                # 1B. Multi-chain TargetSpecV2 (schema-valid!) declares ONLY A:target with NO designable chain ->
                #     blocked pre-dispatch via BOTH direct validate/bind AND real production `gx_decide_revision`
                #     with exact `missing_designable_chain_mapping` reason and 0 submitted jobs!
                ts_no_design_doc = {
                    "schema": "gx.target_spec/2",
                    "target_id": "G1_NO_DESIGN",
                    "hotspot_origin": "researcher_explicit",
                    "entities": [{"chain": "A", "role": "target", "molecule": "protein", "sequence": "ACDEFGHIKL"}],
                }
                sv_bad = sci_verification.validate_science_io_document(ts_no_design_doc)
                self.assertTrue(sv_bad["valid"], f"Negative control TargetSpecV2 must be schema-valid: {sv_bad['errors']}")
                ts_no_design = work / "ts_no_design.json"
                ts_no_design.write_text(json.dumps(ts_no_design_doc), encoding="utf-8")
                art_2c = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="two_chain.cif", src=cif_2c, kind="mmcif_structure", origin="INGEST")
                art_ts_bad = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="ts_no_design.json", src=ts_no_design, kind="gx_target_spec", origin="INGEST")

                class _FakeCtx:
                    def __init__(self, c, r, a):
                        self.conn = c
                        self.run_id = r
                        self._assets = a

                    def read_bytes(self, ref: str) -> bytes:
                        return self._assets.read_bytes(ref)

                    def read_json(self, ref: str):
                        return json.loads(self._assets.read_bytes(ref).decode("utf-8"))

                ctx = _FakeCtx(conn, rid, assets)
                mpnn_params = {"num_sequences": 2, "sampling_temp": 0.1, "weights": "vanilla", "seed": 1}
                with self.assertRaises(ValueError) as e_val:
                    mpnn_mod.validate(ctx, "mpnn-sequence-design@3", [art_2c["artifact_ref"], art_ts_bad["artifact_ref"]], mpnn_params, producers={})
                self.assertIn("missing_designable_chain_mapping", str(e_val.exception))
                with self.assertRaises(ValueError) as e_bind:
                    mpnn_mod.bind(ctx, "mpnn-sequence-design@3", [art_2c["artifact_ref"], art_ts_bad["artifact_ref"]], mpnn_params)
                self.assertIn("missing_designable_chain_mapping", str(e_bind.exception))
                self.assertEqual(conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 0)

                # Production entrypoint `gx_decide_revision` negative control -> SchemaInvalid with exact reason, 0 jobs!
                st_neg, _ = _open_fresh_study(
                    self, run_key="p1c-g1-neg", goal="Design binder sequences without designable chain mapping.",
                    input_files=[{"path": str(cif_2c), "role": "structure"}, {"path": str(ts_no_design), "role": "target_spec"}],
                    extra_spec={"capabilities": ["mpnn-sequence-design@3"]},
                )
                mats_neg = {m["role"]: m["artifact_ref"] for m in st_neg.brief(st_neg.lead)["materials"]}
                with self.assertRaises(SchemaInvalid) as e_prod_neg:
                    st_neg.call(st_neg.lead, "gx_decide_revision", {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Attempt MPNN@3 with missing designable chain.",
                            "evidence_refs": list(mats_neg.values()),
                            "ops": [
                                {"op": "open_branch", "branch": "local:bn", "hypothesis": "Missing designable chain"},
                                {"op": "add_node", "branch": "local:bn", "node": "local:nn", "question": "MPNN without binder chain", "capability": "mpnn-sequence-design@3", "inputs": [mats_neg["structure"], mats_neg["target_spec"]], "parameters": mpnn_params},
                            ],
                        }
                    }, "g1-neg-dec")
                self.assertIn("missing_designable_chain_mapping", str(e_prod_neg.exception))
                self.assertEqual(st_neg.conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (st_neg.run_id,)).fetchone()[0], 0)

                # 1C. Positive control: legal single-chain task passing frozen Draft 2020-12 TargetSpecV2 schema
                #     (role="binder" + hotspot_origin="researcher_explicit" + fixed A:3, NO receptor!)
                #     dispatched through REAL production `gx_decide_revision` + bind + fixed-site verification!
                ts_1c_doc = {
                    "schema": "gx.target_spec/2",
                    "target_id": "G1_ENZYME_1C",
                    "hotspot_origin": "researcher_explicit",
                    "entities": [{"chain": "A", "role": "binder", "molecule": "protein", "sequence": "ACKEFGHIKL"}],
                    "design_constraints": {
                        "fixed_residues": [{"chain": "A", "number": 3, "scheme": "author", "expected_residue": "K"}],
                    },
                }
                sv_1c = sci_verification.validate_science_io_document(ts_1c_doc)
                self.assertEqual(sv_1c["validator"], "jsonschema.Draft202012Validator")
                self.assertTrue(sv_1c["valid"], f"Single-chain TargetSpecV2 schema errors: {sv_1c['errors']}")
                ts_1c = work / "ts_1c.json"
                ts_1c.write_text(json.dumps(ts_1c_doc), encoding="utf-8")
                st_pos, _ = _open_fresh_study(
                    self, run_key="p1c-g1-pos-1c", goal="Single-chain enzyme redesign conserving catalytic site A:3.",
                    input_files=[{"path": str(cif_1c), "role": "structure"}, {"path": str(ts_1c), "role": "target_spec"}],
                    extra_spec={"capabilities": ["mpnn-sequence-design@3"]},
                )
                mats_pos = {m["role"]: m["artifact_ref"] for m in st_pos.brief(st_pos.lead)["materials"]}
                dec_pos = st_pos.call(st_pos.lead, "gx_decide_revision", {
                    "decision": {
                        "mode": "amend",
                        "rationale": "Dispatch legal single-chain MPNN@3 preserving A:3 without demanding a receptor.",
                        "evidence_refs": list(mats_pos.values()),
                        "ops": [
                            {"op": "open_branch", "branch": "local:bp", "hypothesis": "Single-chain catalytic conservation"},
                            {"op": "add_node", "branch": "local:bp", "node": "local:np", "question": "Single-chain MPNN@3", "capability": "mpnn-sequence-design@3", "inputs": [mats_pos["structure"], mats_pos["target_spec"]], "parameters": mpnn_params},
                        ],
                    }
                }, "g1-pos-dec")
                self.assertEqual(dec_pos["task_status"], "ACCEPTED")
                self.assertIn("local:np", dec_pos["aliases"])

                art_1c = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="single_chain.cif", src=cif_1c, kind="mmcif_structure", origin="INGEST")
                art_ts_1c = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="ts_1c.json", src=ts_1c, kind="gx_target_spec", origin="INGEST")
                mpnn_mod.validate(ctx, "mpnn-sequence-design@3", [art_1c["artifact_ref"], art_ts_1c["artifact_ref"]], mpnn_params, producers={})
                bound_1c, params_1c = mpnn_mod.bind(ctx, "mpnn-sequence-design@3", [art_1c["artifact_ref"], art_ts_1c["artifact_ref"]], mpnn_params)
                self.assertEqual(bound_1c["structure"], art_1c["artifact_ref"])
                self.assertEqual(bound_1c["target_spec"], art_ts_1c["artifact_ref"])
                pdb_1c = work / "single_chain.pdb"
                mpnn_script._convert_mmcif_to_pdb(cif_1c, pdb_1c)
                chains_1c = mpnn_script._chain_residues(pdb_1c)
                lengths_1c = {ch: sum(1 for _n, _ic, aa in recs if aa != "-") for ch, recs in chains_1c.items()}
                f1 = mpnn_script._parse_fixed_positions(ts_1c_doc, "", ["A"], lengths_1c, chains_1c)
                self.assertEqual(f1, {"A": [3]})

                # 1D. Quarantined mpnn-sequence-design@1 blocked for unpinned new tasks in BOTH default & formal configs,
                #     while explicit pin `@1` still replays cleanly!
                def _mk_scope(caps):
                    return {"enabled": set(caps), "selectable": {}, "disabled": set(), "is_banned": lambda _c: False}

                for formal_flag in (False, True):
                    fl = {upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: formal_flag}
                    r_only_v1, _, ref_only_v1, rec_only_v1 = version_routing.resolve_with_receipt(
                        "mpnn-sequence-design",
                        _mk_scope(["mpnn-sequence-design@1"]),
                        conn=conn, run_id=rid, flag_overrides=fl,
                    )
                    self.assertIsNone(r_only_v1, f"Must block unpinned @1 when formal={formal_flag}: {rec_only_v1}")
                    self.assertEqual(ref_only_v1, "no_verified_default_version")
                    r_v3, choices_v3, ref_v3, rec_v3 = version_routing.resolve_with_receipt(
                        "mpnn-sequence-design",
                        _mk_scope(["mpnn-sequence-design@1", "mpnn-sequence-design@2", "mpnn-sequence-design@3"]),
                        conn=conn, run_id=rid, flag_overrides=fl,
                    )
                    if formal_flag:
                        self.assertEqual(r_v3, "mpnn-sequence-design@3")
                        self.assertIsNone(ref_v3)
                    else:
                        # Default config: @1 quarantined so NEVER in choices/resolved; only @2/@3 remain!
                        self.assertNotEqual(r_v3, "mpnn-sequence-design@1")
                        self.assertNotIn("mpnn-sequence-design@1", choices_v3)
                    r_pin, _, ref_pin, _ = version_routing.resolve_with_receipt(
                        "mpnn-sequence-design@1",
                        _mk_scope(["mpnn-sequence-design@1", "mpnn-sequence-design@3"]),
                        conn=conn, run_id=rid, flag_overrides=fl,
                    )
                    self.assertEqual(r_pin, "mpnn-sequence-design@1")
                    self.assertIsNone(ref_pin)
            finally:
                conn.close()

    # ==================================================================
    # Group 2: Legacy MPNN@1 slash-delimited seqA/seqB (49/92, 50/92 muts)
    #          blocked across real JobService._settle, SQLite, & all 4 paths
    # ==================================================================
    def test_02_legacy_mpnn_v1_slash_format_blocked_across_settle_and_4_paths(self) -> None:
        ts_1qys = PORTABLE / "1qys/1qys_target_spec.json"
        mpnn_v1_coh = PORTABLE / "1qys/1qys_mpnn_v1_slash_cohort.json"
        self.assertTrue(ts_1qys.is_file() and mpnn_v1_coh.is_file())

        with tempfile.TemporaryDirectory(prefix="gx-1c-g2-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c_g2"
                _seed_run(conn, rid)
                ts_art = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="1qys_target_spec.json", src=ts_1qys, kind="gx_target_spec", origin="INGEST")

                jid = "gxj_1c_mpnn_v1"
                settled = _run_real_job_settle(
                    conn, assets,
                    run_id=rid, job_id=jid,
                    capability_id="mpnn-sequence-design", capability_version="1",
                    admission_inputs=[{"role": "target_spec", "artifact_ref": ts_art["artifact_ref"], "sha256": ts_art["sha256"]}],
                    outputs_contract=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
                    staged_files={"candidate-cohort.json": mpnn_v1_coh.read_bytes()},
                )
                self.assertEqual(settled["status"], "SUCCEEDED")

                rec_row = conn.execute(
                    "SELECT overall_scientific_verdict, receptor_mutation_count, receipt_artifact_ref "
                    "FROM p0_sci_verification_receipts WHERE job_id=?",
                    (jid,),
                ).fetchone()
                self.assertIsNotNone(rec_row)
                self.assertEqual(rec_row[0], "CONTRADICTED")
                self.assertEqual(int(rec_row[1]), 99)  # 49/92 + 50/92 mutations!
                self.assertIsNotNone(rec_row[2])

                coh_art = conn.execute(
                    "SELECT artifact_ref FROM artifacts WHERE job_id=? AND rel_path='files/candidate-cohort.json'",
                    (jid,),
                ).fetchone()[0]

                # All 4 consumption paths HARD-BLOCKED with CONTRADICTED!
                for path_kind in ("named_port", "default_result_ref", "direct_artifact_ref"):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as err:
                        consumption_gate.check_artifact_consumable(
                            conn, rid, coh_art,
                            consumer_capability="af2-macrocycle-cofold-eval@1",
                            consumption_path=path_kind,
                        )
                    self.assertEqual(err.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as err_c:
                    consumption_gate.check_cache_reuse_consumable(
                        conn, rid,
                        source_node={"node_id": "node_mpnn_v1", "job_id": jid, "result_ref": coh_art},
                        consumer_capability="af2-macrocycle-cofold-eval@1",
                        input_refs=[coh_art],
                    )
                self.assertEqual(err_c.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")
            finally:
                conn.close()

    # ==================================================================
    # Group 3: Rosetta@3 missing derived conformer SHA or candidate ID
    # ==================================================================
    def test_03_rosetta_v3_missing_derived_sha_or_id_anti_misattribution(self) -> None:
        ros_script = _load_mod("rosetta_v3_script_1c", ROSETTA_V3_SCRIPT)
        with tempfile.TemporaryDirectory(prefix="gx-1c-g3-") as td:
            work = Path(td)
            cif = _make_two_chain_cif(work / "complex.cif", "ACDEFGHIKL", "MNKQRSTVWY")
            cif_sha = _sha256_file(cif)
            spec = {
                "schema": "gx.target_spec/2",
                "target_id": "G3",
                "entities": [
                    {"chain": "A", "role": "receptor", "sequence": "ACDEFGHIKL"},
                    {"chain": "B", "role": "binder", "sequence": "MNKQRSTVWY"},
                ],
            }

            # Case A: derived_candidate with matching sequence, BUT missing expected conformer SHA!
            coh_no_sha = work / "coh_no_sha.json"
            coh_no_sha.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "G3",
                "candidates": [{
                    "candidate_id": "cand-001",
                    "member_id": "cand-001",
                    "sequence": "MNKQRSTVWY",
                    "chemistry": "linear",
                }],
            }), encoding="utf-8")
            prov_a = ros_script.verify_scoring_coordinate_provenance(
                cif, spec, candidate_cohort_path=coh_no_sha, scoring_role="derived_candidate",
            )
            self.assertFalse(prov_a["attributed_to_redesigned_candidate"])
            self.assertEqual(prov_a["attribution_status"], "UNASSESSED")

            # Case B: derived_candidate missing candidate identity even with SHA -> UNASSESSED, NOT attributed!
            coh_no_id = work / "coh_no_id.json"
            coh_no_id.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "G3",
                "candidates": [{
                    "sequence": "MNKQRSTVWY",
                    "chemistry": "linear",
                    "structure": {"format": "mmcif", "sha256": cif_sha},
                }],
            }), encoding="utf-8")
            prov_noid = ros_script.verify_scoring_coordinate_provenance(
                cif, spec, candidate_cohort_path=coh_no_id, scoring_role="derived_candidate",
            )
            self.assertFalse(prov_noid["attributed_to_redesigned_candidate"])
            self.assertEqual(prov_noid["attribution_status"], "UNASSESSED")

            # Case C: derived_candidate where originals prove parent SHA -> eval_role="parent_baseline", NOT attributed!
            coh_parent = work / "coh_parent.json"
            coh_parent.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "G3",
                "candidates": [{
                    "candidate_id": "cand-001",
                    "member_id": "cand-001",
                    "sequence": "MNKQRSTVWY",
                    "chemistry": "linear",
                    "evaluation_lineage": {"parent_structure_sha256": cif_sha},
                }],
            }), encoding="utf-8")
            prov_b = ros_script.verify_scoring_coordinate_provenance(
                cif, spec, candidate_cohort_path=coh_parent, scoring_role="derived_candidate",
            )
            self.assertFalse(prov_b["attributed_to_redesigned_candidate"])
            self.assertEqual(prov_b["eval_role"], "parent_baseline")
            self.assertEqual(prov_b["attribution_status"], "parent_baseline")

            # Case D (positive): matching candidate_id + matching expected derived structure SHA -> attributed!
            coh_ok = work / "coh_ok.json"
            coh_ok.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "G3",
                "candidates": [{
                    "candidate_id": "cand-001",
                    "member_id": "cand-001",
                    "sequence": "MNKQRSTVWY",
                    "chemistry": "linear",
                    "structure": {"format": "mmcif", "sha256": cif_sha},
                }],
            }), encoding="utf-8")
            prov_c = ros_script.verify_scoring_coordinate_provenance(
                cif, spec, candidate_cohort_path=coh_ok, scoring_role="derived_candidate",
            )
            self.assertTrue(prov_c["attributed_to_redesigned_candidate"])
            self.assertEqual(prov_c["eval_role"], "candidate_eval")
            self.assertEqual(prov_c["attribution_status"], "attributed_derived_candidate")

    # ==================================================================
    # Group 4: Geometry FAIL / empty CIF / stripped _struct_conn /
    #          6BEN labeled sidechain_lactam / Boltz@5 parse_graph_confirmed
    # ==================================================================
    def test_04_geometry_fail_empty_cif_missing_struct_conn_lactam_and_boltz5_parse_graph(self) -> None:
        ben_cif = PORTABLE / "6ben/6BEN.cif"
        ben_ts = PORTABLE / "6ben/target-6ben.json"
        self.assertTrue(ben_cif.is_file() and ben_ts.is_file())

        with tempfile.TemporaryDirectory(prefix="gx-1c-g4-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c_g4"
                _seed_run(conn, rid)
                ts_art = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="target-6ben.json", src=ben_ts, kind="gx_target_spec", origin="INGEST")

                def _settle_case(tag: str, cap_id: str, cap_ver: str, cif_path: Path, chem: str, extra_files: dict[str, Path] | None = None):
                    jid = f"gxj_1c_g4_{tag}"
                    cif_bytes = cif_path.read_bytes()
                    coh_doc = {
                        "schema": "gx.candidate_cohort/4",
                        "cohort_id": f"coh-{tag}",
                        "target_id": "6BEN",
                        "produced_by": {"capability": f"{cap_id}@{cap_ver}", "env_id": "control-plane-python", "randomness": {"mode": "deterministic"}},
                        "candidates": [{
                            "candidate_id": f"cand-{tag}",
                            "member_id": f"cand-{tag}",
                            "sequence": "KLKLKLKL",
                            "chemistry": chem,
                            "structure": {"format": "mmcif", "sha256": hashlib.sha256(cif_bytes).hexdigest()},
                            "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                        }],
                        "denominators": {"generated": 1, "evaluated": 1, "passed": 1, "promotable": 1, "rejected": 0},
                    }
                    staged_map = {
                        "candidate-cohort.json": json.dumps(coh_doc).encode("utf-8"),
                        "refolded-complex.cif": cif_bytes,
                    }
                    out_contract = [
                        {"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True},
                        {"name": "refolded-complex.cif", "kind": "mmcif_structure", "required": True},
                        {"name": "boltz-parse-verification.json", "kind": "json_report", "required": False},
                    ]
                    for ename, esrc in (extra_files or {}).items():
                        staged_map[ename] = esrc.read_bytes()
                    settled = _run_real_job_settle(
                        conn, assets, run_id=rid, job_id=jid,
                        capability_id=cap_id, capability_version=cap_ver,
                        admission_inputs=[{"role": "target_spec", "artifact_ref": ts_art["artifact_ref"], "sha256": ts_art["sha256"]}],
                        outputs_contract=out_contract,
                        staged_files=staged_map,
                    )
                    self.assertEqual(settled["status"], "SUCCEEDED")
                    s_ref = conn.execute(
                        "SELECT artifact_ref FROM artifacts WHERE job_id=? AND rel_path='files/refolded-complex.cif'", (jid,)
                    ).fetchone()[0]
                    r_row = conn.execute(
                        "SELECT overall_scientific_verdict, summary_json, receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (jid,)
                    ).fetchone()
                    full_receipt = json.loads(assets.read_bytes(r_row[2]).decode("utf-8")) if r_row and r_row[2] else {}
                    return jid, s_ref, (r_row[0], r_row[1], full_receipt)

                # 4A. Unclosed head-to-tail macrocycle -> blocked!
                unclosed = _make_unclosed_cyclic_cif(work / "unclosed.cif")
                _, ref_unclosed, _ = _settle_case("unclosed", "af2-macrocycle-cofold-eval", "1", unclosed, "head_to_tail_amide")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(conn, rid, ref_unclosed, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")

                # 4B. Empty 0-atom CIF -> blocked!
                empty_cif = work / "empty.cif"
                empty_cif.write_text("data_empty\n#\n", encoding="utf-8")
                _, ref_empty, _ = _settle_case("empty", "af2-macrocycle-cofold-eval", "1", empty_cif, "head_to_tail_amide")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(conn, rid, ref_empty, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")

                # 4C. 6BEN with _struct_conn deleted -> blocked!
                ben_text = ben_cif.read_text(encoding="utf-8")
                stripped_lines = []
                in_sc = False
                for ln in ben_text.splitlines():
                    if ln.strip().startswith("_struct_conn."):
                        in_sc = True
                        continue
                    if in_sc:
                        if ln.strip() == "#" or ln.strip().startswith("loop_") or ln.strip().startswith("_"):
                            in_sc = False
                            if not ln.strip().startswith("_struct_conn."):
                                stripped_lines.append(ln)
                        continue
                    stripped_lines.append(ln)
                ben_no_conn = work / "6BEN_no_conn.cif"
                ben_no_conn.write_text("\n".join(stripped_lines) + "\n", encoding="utf-8")
                _, ref_noconn, _ = _settle_case("noconn", "af3-macrocycle-cofold-eval", "2", ben_no_conn, "head_to_tail_amide")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(conn, rid, ref_noconn, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")

                # 4D. 6BEN head-to-tail (1.335 A) mislabeled `sidechain_lactam` -> NEVER falls back to C-N; blocked!
                cl_lac = sm.check_specified_closure(sm.parse_structure_file(ben_cif), "A", chemistry="sidechain_lactam", require_struct_conn=True)
                self.assertNotEqual(cl_lac["verdict"], "PASS")
                self.assertEqual(cl_lac["verdict"], "UNASSESSED")
                self.assertIsNone(cl_lac["bond_length_angstrom"])
                self.assertFalse(cl_lac["bond_length_in_range"])
                _, ref_lac, _ = _settle_case("lactam", "af3-macrocycle-cofold-eval", "2", ben_cif, "sidechain_lactam")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(conn, rid, ref_lac, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")

                # 4E. Authentic Boltz@5 `gx.boltz_parse_verification/1` format (chain objects + 2-endpoint-array bonds):
                #     verify producer schema -> real JobService._settle receipt -> formal consumption gate!
                #     Uses true 6BEN.cif residue identities (DAR-GLN-DPR-DGN-ARG-DGL-PRO-GLN).
                ben_residues = ["DAR", "GLN", "DPR", "DGN", "ARG", "DGL", "PRO", "GLN"]
                ben_mods = [
                    {"position": 1, "ccd": "DAR"},
                    {"position": 3, "ccd": "DPR"},
                    {"position": 4, "ccd": "DGN"},
                    {"position": 6, "ccd": "DGL"},
                ]
                ben_expected_chains = {
                    "A": {
                        "sequence": "RQPQREPQ",
                        "cyclic": True,
                        "cyclic_period": 8,
                        "modifications": ben_mods,
                        "expected_residues": ben_residues,
                    }
                }
                ben_expected_bonds = [{
                    "kind": "head_to_tail_amide",
                    "atom1": ["A", 8, "C"],
                    "atom2": ["A", 1, "N"],
                    "source": "head_to_tail_cyclic_definition",
                }]
                boltz_schema_pin = "a3547d35c5ef858aaf8f324677b6f091c96a1a2d04abb0121f8d5c159c18785e"

                bpv_bad = work / "bpv_bad.json"
                bpv_bad.write_text(json.dumps({
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_module_path": "/opt/boltz/data/parse/schema.py",
                    "parser_module_sha256": boltz_schema_pin,
                    "expected_parser_sha256": boltz_schema_pin,
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": False,
                    "expected_chains": ben_expected_chains,
                    "parsed_chains": [{
                        "name": "A",
                        "entity_id": 0,
                        "cyclic_period": 0,
                        "residues": ben_residues,
                    }],
                    "expected_bonds": ben_expected_bonds,
                    "parsed_bonds": [],
                    "issues": ["Chain A parsed cyclic_period=0 != expected 8"],
                }), encoding="utf-8")
                jid_bbad, ref_bbad, rec_bbad = _settle_case(
                    "boltz_bad", "macrocycle-boltz2-cofold-eval", "5", ben_cif, "head_to_tail_amide",
                    extra_files={"boltz-parse-verification.json": bpv_bad},
                )
                l2_bad = (rec_bbad[2].get("layer2_model_actual_read") or {}).get("boltz_preflight") or {}
                self.assertEqual(l2_bad.get("schema"), "gx.boltz_parse_verification/1")
                self.assertIs(l2_bad.get("parse_graph_confirmed"), False)
                self.assertEqual(l2_bad.get("parsed_chain_names"), ["A"])
                self.assertEqual(l2_bad["parsed_chains"][0]["name"], "A")
                self.assertEqual(l2_bad["parsed_chains"][0]["cyclic_period"], 0)
                self.assertEqual(l2_bad.get("parsed_bonds"), [])
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(conn, rid, ref_bbad, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")

                # Positive control: authentic Boltz@5 parse graph confirmed (chain objects + endpoint-array bonds) -> ELIGIBLE!
                bpv_ok = work / "bpv_ok.json"
                bpv_ok.write_text(json.dumps({
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_module_path": "/opt/boltz/data/parse/schema.py",
                    "parser_module_sha256": boltz_schema_pin,
                    "expected_parser_sha256": boltz_schema_pin,
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "expected_chains": ben_expected_chains,
                    "parsed_chains": [{
                        "name": "A",
                        "entity_id": 0,
                        "cyclic_period": 8,
                        "residues": ben_residues,
                    }],
                    "expected_bonds": ben_expected_bonds,
                    "parsed_bonds": [
                        [["A", 8, "GLN", "C"], ["A", 1, "DAR", "N"]],
                    ],
                    "issues": [],
                }), encoding="utf-8")
                _, ref_bok, rec_bok = _settle_case(
                    "boltz_ok", "macrocycle-boltz2-cofold-eval", "5", ben_cif, "head_to_tail_amide",
                    extra_files={"boltz-parse-verification.json": bpv_ok},
                )
                self.assertEqual(rec_bok[0], "VERIFIED")
                l2_ok = (rec_bok[2].get("layer2_model_actual_read") or {}).get("boltz_preflight") or {}
                self.assertEqual(l2_ok.get("schema"), "gx.boltz_parse_verification/1")
                self.assertIs(l2_ok.get("parse_graph_confirmed"), True)
                self.assertIs(l2_ok.get("parser_pin_matched"), True)
                self.assertEqual(l2_ok.get("parsed_chain_names"), ["A"])
                self.assertEqual(l2_ok["parsed_chains"][0]["cyclic_period"], 8)
                self.assertEqual(l2_ok["parsed_chains"][0]["residues"], ben_residues)
                self.assertEqual(l2_ok["parsed_bonds"], [[["A", 8, "GLN", "C"], ["A", 1, "DAR", "N"]]])
                v_ok = consumption_gate.check_artifact_consumable(conn, rid, ref_bok, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref")
                self.assertTrue(v_ok["eligible"])
            finally:
                conn.close()

    # ==================================================================
    # Group 5: Non-Gly omitted sidechains + AP.Novo@4 missing motif ref
    #          + python_transform NaN/Inf vs "NaN" string & schema null
    # ==================================================================
    def test_05_non_gly_omitted_sidechains_apnovo_v4_missing_ref_and_python_transform_nan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c-g5-") as td:
            work = Path(td)
            # 5A. Non-Gly omitted sidechain rows -> valid_sidechain_atom_fraction < 1.0, all_atom_assessable=False, clash UNASSESSED
            bb_cif = _make_backbone_only_non_gly_cif(work / "bb_only_nongly.cif")
            s_bb = sm.parse_structure_file(bb_cif)
            ch_p = s_bb.chain("P")
            assert ch_p is not None
            self.assertEqual(ch_p.valid_backbone_fraction, 1.0)
            self.assertLess(ch_p.valid_sidechain_atom_fraction, 1.0)
            self.assertEqual(ch_p.valid_sidechain_atom_fraction, 0.0)
            self.assertFalse(ch_p.all_atom_assessable)
            self.assertGreater(ch_p.omitted_sidechain_heavy_atoms, 0)
            clash = sm.check_clashes_and_hotspots(s_bb, ligand_chain_id="P")
            self.assertEqual(clash["all_atom_clash_status"], "UNASSESSED")

            # Stage-1@7 also rejects missing fixed receptor chain & unmapped forbidden_residues!
            ts_req_rec = work / "ts_req_rec.json"
            ts_req_rec.write_text(json.dumps({
                "schema": "gx.target_spec/2",
                "target_id": "G5_REC",
                "entities": [
                    {"chain": "A", "role": "receptor", "sequence": "ACDEFGHIKL"},
                    {"chain": "P", "role": "binder", "sequence": "LKFDEW", "chemistry": "head_to_tail_amide"},
                ],
                "forbidden_residues": [{"chain": "A", "number": 999}],
            }), encoding="utf-8")
            s1_out = work / "s1_v7_missing_rec"
            p_s1 = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(STAGE1_V7_SCRIPT),
                    "--structure", str(bb_cif),
                    "--target-spec", str(ts_req_rec),
                    "--controls", str(CONTROLS_DIR),
                    "--out", str(s1_out),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(p_s1.returncode, 0, p_s1.stdout + p_s1.stderr)
            s1_qc = json.loads((s1_out / "stage1-qc.json").read_text(encoding="utf-8"))
            self.assertEqual(s1_qc["overall_verdict"], "CONTRADICTED")
            self.assertEqual(s1_qc["all_atom_clash_verdict"], "UNASSESSED")

            # 5B. AP.Novo@4 with perturbed prediction & missing reference motif -> geometry_ok=None, passed=0!
            motif_cif_text = """data_motif
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
ATOM 1 N N GLU A 1 A 10 0.0 0.0 0.0 1.0
ATOM 2 C CA GLU A 1 A 10 1.46 0.0 0.0 1.0
ATOM 3 C C GLU A 1 A 10 2.0 1.4 0.0 1.0
ATOM 4 O O GLU A 1 A 10 2.0 2.4 0.0 1.0
ATOM 5 C CB GLU A 1 A 10 2.0 -0.8 1.2 1.0
ATOM 6 N N SER A 2 A 20 8.0 0.0 0.0 1.0
ATOM 7 C CA SER A 2 A 20 9.46 0.0 0.0 1.0
ATOM 8 C C SER A 2 A 20 10.0 1.4 0.0 1.0
ATOM 9 O O SER A 2 A 20 10.0 2.4 0.0 1.0
ATOM 10 C CB SER A 2 A 20 10.0 -0.8 1.2 1.0
"""
            # Input structure lacks motif residues -> motif_rmsd_angstrom is None (missing reference motif!)
            in_noref = _make_single_chain_cif(work / "in_noref.cif", "ACDEF")
            ap_ts = work / "apnovo_ts.json"
            ap_ts.write_text(json.dumps({
                "schema": "gx.target_spec/1",
                "target_id": "G5_ENZYME",
                "design_constraints": {
                    "catalytic_site": [
                        {"chain": "A", "residue_number": 10, "residue_name": "GLU"},
                        {"chain": "A", "residue_number": 20, "residue_name": "SER"},
                    ],
                },
            }), encoding="utf-8")
            exist_dir = work / "ap_existing"
            exist_dir.mkdir()
            # Prediction has matching residue identities (GLU 10, SER 20) with NO reference motif file!
            (exist_dir / "design_0000.cif").write_text(motif_cif_text, encoding="utf-8")
            out_ap = work / "apnovo_v4_out"
            p_ap = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(APNOVO_V4_SCRIPT),
                    "--structure", str(in_noref),
                    "--target-spec", str(ap_ts),
                    "--source-tree", str(work),
                    "--weights", str(work),
                    "--verify-existing-dir", str(exist_dir),
                    "--out", str(out_ap),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(p_ap.returncode, 0, p_ap.stdout + p_ap.stderr)
            ap_rep = json.loads((out_ap / "candidate-cohort.json").read_text(encoding="utf-8"))
            self.assertEqual(ap_rep["denominators"]["passed"], 0)
            ver0 = ap_rep["rejected"][0]["verification"]
            self.assertIsNone(ver0["geometry_ok"])
            self.assertEqual(ver0["geometry_status"], "UNASSESSED")
            self.assertFalse(ver0["motif_landed"])

            # 5C. Production gx_python_transform rejects bare NaN/Inf/overflow while preserving "NaN" string & JSON null!
            inp_txt = work / "sample.txt"
            inp_txt.write_text("value reported as NaN in literature table\n", encoding="utf-8")
            study, _ = _open_fresh_study(
                self,
                run_key="p1c-g5-xform-nan",
                goal="Test python_transform JSON finite numbers, string NaN, and nullable fields.",
                input_files=[{"path": str(inp_txt), "role": "literature"}],
            )
            mat_ref = study.brief(study.lead)["materials"][0]["artifact_ref"]

            # Bare NaN JSON output -> SchemaInvalid!
            with self.assertRaises(SchemaInvalid):
                study.call(
                    study.lead,
                    "gx_python_transform",
                    {
                        "inputs": [mat_ref],
                        "code": 'open(OUTPUT_PATH, "w").write("{\\"score\\": NaN}")\n',
                        "output_filename": "metrics.json",
                        "description": "Emit bare NaN (must be rejected).",
                    },
                    "xform-nan-bad",
                )

            # Float overflow 1e400 -> SchemaInvalid!
            with self.assertRaises(SchemaInvalid):
                study.call(
                    study.lead,
                    "gx_python_transform",
                    {
                        "inputs": [mat_ref],
                        "code": 'open(OUTPUT_PATH, "w").write("{\\"score\\": 1e400}")\n',
                        "output_filename": "metrics.json",
                        "description": "Emit overflow Infinity (must be rejected).",
                    },
                    "xform-inf-bad",
                )

            # Control: text string containing "NaN" AND schema-allowed JSON null -> ACCEPTED!
            ok_res = study.call(
                study.lead,
                "gx_python_transform",
                {
                    "inputs": [mat_ref],
                    "code": (
                        'import json\n'
                        'doc = {"literature_quote": "Original paper reported NaN for Kd", "kd_nm": None, "finite_score": 1.25}\n'
                        'open(OUTPUT_PATH, "w").write(json.dumps(doc))\n'
                    ),
                    "output_filename": "clean.json",
                    "description": "Preserve literal NaN text and nullable kd_nm.",
                },
                "xform-nan-str-ok",
            )
            self.assertIn("artifact_ref", ok_res)
            saved_doc = json.loads(ArtifactService(study.conn).read_bytes(ok_res["artifact_ref"]).decode("utf-8"))
            self.assertIn("NaN", saved_doc["literature_quote"])
            self.assertIsNone(saved_doc["kd_nm"])

    # ==================================================================
    # Group 6: Mixed cohort (A rejected + B eligible) physical slicing
    #          through production v6_jobs into EC5@3 + diagnostic contrast
    # ==================================================================
    def test_06_mixed_cohort_physical_slicing_via_v6_jobs_into_ec5_v3(self) -> None:
        study, work = _open_fresh_study(self, run_key="p1c-g6-mixed", goal="Mixed cohort physical slicing into EC5@3.")
        conn = study.conn
        assets = ArtifactService(conn)
        rid = study.run_id
        if True:
            try:
                cif_a = _make_two_chain_cif(work / "cand_a.cif", "ACDEFGHIKL", "AAAAAAAAAA")
                cif_b = _make_two_chain_cif(work / "cand_b.cif", "ACDEFGHIKL", "MNKQRSTVWY")
                sha_a, sha_b = _sha256_file(cif_a), _sha256_file(cif_b)

                jid_up = "gxj_1c_g6_up"
                _seed_job_for_settle(
                    conn, assets, run_id=rid, job_id=jid_up,
                    capability_id="macrocycle-stage1-filter", capability_version="7",
                    admission_inputs=[], outputs_contract=[], staging_dir=work / "s_up" / "out", status="SUCCEEDED",
                )
                art_a = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_up}", rel_path="cand_a.cif", src=cif_a, kind="mmcif_structure", job_id=jid_up)
                art_b = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_up}", rel_path="cand_b.cif", src=cif_b, kind="mmcif_structure", job_id=jid_up)

                mixed_doc = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "mixed-ab",
                    "target_id": "G6",
                    "produced_by": {"capability": "macrocycle-stage1-filter@7", "env_id": "control-plane-python"},
                    "candidates": [
                        {
                            "candidate_id": "cand-A-bad",
                            "member_id": "cand-A-bad",
                            "sequence": "AAAAAAAAAA",
                            "chemistry": "linear",
                            "structure": {"format": "mmcif", "sha256": sha_a},
                            "scores": [
                                {"metric": "ipae", "value": 4.0, "unit": "angstrom"},
                                {"metric": "iptm", "value": 0.85, "unit": "1"},
                            ],
                            "verdicts": {"overall_verdict": "REJECTED", "passed_all": False},
                        },
                        {
                            "candidate_id": "cand-B-good",
                            "member_id": "cand-B-good",
                            "sequence": "MNKQRSTVWY",
                            "chemistry": "linear",
                            "structure": {"format": "mmcif", "sha256": sha_b},
                            "scores": [
                                {"metric": "ipae", "value": 5.2, "unit": "angstrom"},
                                {"metric": "iptm", "value": 0.82, "unit": "1"},
                            ],
                            "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                        },
                    ],
                    "denominators": {"generated": 2, "evaluated": 2, "passed": 1, "promotable": 1, "rejected": 1},
                }
                mixed_p = work / "mixed-cohort.json"
                mixed_p.write_text(json.dumps(mixed_doc), encoding="utf-8")
                coh_art = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_up}", rel_path="candidate-cohort.json", src=mixed_p, kind="gx_candidate_cohort", job_id=jid_up)

                # Seed A=INELIGIBLE_REJECTED and B=ELIGIBLE in ledger
                receipt_doc = {
                    "overall_scientific_verdict": "VERIFIED",
                    "schema_valid": True,
                    "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                    "consumption_eligibility": [
                        {
                            "member_id": "cand-A-bad",
                            "structure_sha256": sha_a,
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                            "eligibility_status": "INELIGIBLE_REJECTED",
                            "reason": "closure_failed",
                            "output_name": "cand_a.cif",
                        },
                        {
                            "member_id": "cand-B-good",
                            "structure_sha256": sha_b,
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                            "eligibility_status": "ELIGIBLE",
                            "reason": "verified_pass",
                            "output_name": "cand_b.cif",
                        },
                    ],
                }
                with store.transaction(conn, transaction_owner="Test1C", operation="seed_mixed_elig", run_id=rid) as tx:
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id=jid_up, capability="macrocycle-stage1-filter@7",
                        receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj(receipt_doc),
                        receipt_doc=receipt_doc,
                        published_by_name={"candidate-cohort.json": coh_art, "cand_a.cif": art_a, "cand_b.cif": art_b},
                    )

                # 6A. Production `v6_jobs._dependencies` (default_result_ref & direct_artifact_ref) for formal EC5@3
                #     -> physically delivers ONLY B (0 trace of A)!
                from gx_core.p0 import v6_jobs
                vis_g6 = [m["artifact_ref"] for m in study.brief(study.lead)["materials"]]
                dec_g6 = study.call(study.lead, "gx_decide_revision", {
                    "decision": {
                        "mode": "amend",
                        "rationale": "Open branch for mixed cohort slicing test.",
                        "evidence_refs": vis_g6,
                        "ops": [{"op": "open_branch", "branch": "local:bg6", "hypothesis": "Mixed cohort test", "budget_limits": {"job_submissions": 5}}],
                    }
                }, "g6-seed-dec")
                with store.transaction(conn, transaction_owner="Test1C", operation="seed_g6_node", run_id=rid) as tx:
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("n_up_mixed", rid, dec_g6["aliases"]["local:bg6"], 1, dec_g6["decision_ref"], json.dumps({"op": "add_node", "capability": "macrocycle-stage1-filter@7"}), "op_g6", "SUCCEEDED", jid_up, coh_art["artifact_ref"]),
                    )
                dep_refs = v6_jobs._dependencies(
                    conn,
                    {"run_id": rid, "node_id": "n_ec5_consumer"},
                    {"capability": "eval-protein-binder-standard@3", "depends_on": ["n_up_mixed"], "inputs": ["n_up_mixed"]},
                )
                self.assertEqual(len(dep_refs), 1)
                sliced_ref = dep_refs[0]
                self.assertNotEqual(sliced_ref, coh_art["artifact_ref"])

                # Inspect ACTUAL delivered file bytes & run real EC5@3 on it!
                sliced_doc = json.loads(assets.read_bytes(sliced_ref).decode("utf-8"))
                self.assertEqual([c["member_id"] for c in sliced_doc["candidates"]], ["cand-B-good"])
                self.assertEqual(sliced_doc["slice_provenance"]["parent_cohort_sha256"], coh_art["sha256"])
                self.assertEqual(sliced_doc["slice_provenance"]["filter_mask"]["eligible_member_ids"], ["cand-B-good"])
                self.assertEqual(sliced_doc["slice_provenance"]["filter_mask"]["excluded_member_ids"], ["cand-A-bad"])

                delivered_path = work / "ec5_delivered.json"
                delivered_path.write_text(json.dumps(sliced_doc), encoding="utf-8")
                ec5_out = work / "ec5_out"
                p_ec5 = subprocess.run(
                    [sys.executable, "-I", "-B", str(EC5_V3_SCRIPT), "--report-json", str(delivered_path), "--out", str(ec5_out)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p_ec5.returncode, 0, p_ec5.stdout + p_ec5.stderr)
                ec5_res = json.loads((ec5_out / "eval-verdict.json").read_text(encoding="utf-8"))
                self.assertEqual(ec5_res["member_ids"], ["cand-B-good"])
                self.assertEqual(ec5_res["evaluated_count"], 1)

                # 6B. Verify EC5@3 evaluates ALL members (no candidates[0] truncation!) when given 2 eligible members
                both_p = work / "both_eligible.json"
                both_p.write_text(json.dumps(mixed_doc), encoding="utf-8")
                ec5_both = work / "ec5_both"
                p_ec5_both = subprocess.run(
                    [sys.executable, "-I", "-B", str(EC5_V3_SCRIPT), "--report-json", str(both_p), "--out", str(ec5_both)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p_ec5_both.returncode, 0, p_ec5_both.stdout + p_ec5_both.stderr)
                ec5_both_res = json.loads((ec5_both / "eval-verdict.json").read_text(encoding="utf-8"))
                self.assertEqual(ec5_both_res["evaluated_count"], 2)
                self.assertEqual(ec5_both_res["member_ids"], ["cand-A-bad", "cand-B-good"])

                # 6C. Diagnostic read-only port STILL reads original A+B untouched
                diag_gate = consumption_gate.check_artifact_consumable(
                    conn, rid, coh_art["artifact_ref"],
                    consumer_capability="macrocycle-target-prep@2",
                    consumption_path="direct_artifact_ref",
                    explicit_purpose=consumption_gate.PURPOSE_AUDIT_READONLY,
                )
                diag_ref = consumption_gate.materialize_filtered_cohort_if_needed(
                    conn, rid, coh_art["artifact_ref"], diag_gate, purpose=consumption_gate.PURPOSE_AUDIT_READONLY,
                )
                self.assertEqual(diag_ref, coh_art["artifact_ref"])
                self.assertEqual(len(json.loads(assets.read_bytes(diag_ref).decode("utf-8"))["candidates"]), 2)

                # 6D. Forwarding that diagnostic ref back into formal EC5@3 STILL enforces physical slicing (B only)!
                rebound_refs = v6_jobs._dependencies(
                    conn,
                    {"run_id": rid, "node_id": "n_ec5_from_diag"},
                    {"capability": "eval-protein-binder-standard@3", "depends_on": [], "inputs": [diag_ref]},
                )
                rebound_ref = rebound_refs[0]
                rebound_doc = json.loads(assets.read_bytes(rebound_ref).decode("utf-8"))
                self.assertEqual([c["member_id"] for c in rebound_doc["candidates"]], ["cand-B-good"])
                self.assertNotEqual(rebound_ref, diag_ref)
            finally:
                pass

    # ==================================================================
    # Group 7: Monotonic anti-launder + missing-ref valid supplement
    # ==================================================================
    def test_07_monotonic_anti_launder_and_missing_ref_supplement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c-g7-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c_g7"
                _seed_run(conn, rid)
                cif_x = _make_single_chain_cif(work / "conf_x.cif", "ACDEFGHIKL")
                sha_x = _sha256_file(cif_x)
                crit_sha = "c" * 64

                # 7A. REJECTED then ELIGIBLE (same run, member, sha, criteria, purpose) -> stays REJECTED & preserves original receipt!
                art_old = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/j1", rel_path="x1.cif", src=cif_x, kind="mmcif_structure", job_id="gxj_rej_1")
                art_new = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/j2", rel_path="x2.cif", src=cif_x, kind="mmcif_structure", job_id="gxj_ok_2")

                with store.transaction(conn, transaction_owner="Test1C", operation="g7_rej", run_id=rid) as tx:
                    ev1 = store.append_event(tx, run_id=rid, kind="job.transition", actor="gx", subject_kind="job", subject_id="gxj_rej_1", new_state="SUCCEEDED", payload={})
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id="gxj_rej_1", capability="af2-macrocycle-cofold-eval@1",
                        receipt_artifact_ref="gxa_orig_rej_receipt", receipt_sha256="1" * 64,
                        receipt_doc={
                            "overall_scientific_verdict": "CONTRADICTED",
                            "schema_valid": True,
                            "criteria_sha256": crit_sha,
                            "layer3_coordinate_recomputation": {"total_chiral_inversions": 4, "total_receptor_mutations": 0},
                            "consumption_eligibility": [{
                                "member_id": "mem-X",
                                "structure_sha256": sha_x,
                                "criteria_sha256": crit_sha,
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "INELIGIBLE_CONTRADICTED",
                                "reason": "chiral_inversion_4_of_8",
                                "output_name": "x1.cif",
                            }],
                        },
                        published_by_name={"x1.cif": art_old},
                        settlement_event_id=ev1,
                    )
                # Attempt to launder with a fresh ELIGIBLE rerun on a new artifact_ref of the SAME structure SHA!
                with store.transaction(conn, transaction_owner="Test1C", operation="g7_launder", run_id=rid) as tx:
                    ev2 = store.append_event(tx, run_id=rid, kind="job.transition", actor="gx", subject_kind="job", subject_id="gxj_ok_2", new_state="SUCCEEDED", payload={})
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id="gxj_ok_2", capability="af2-macrocycle-cofold-eval@1",
                        receipt_artifact_ref="gxa_launder_receipt", receipt_sha256="2" * 64,
                        receipt_doc={
                            "overall_scientific_verdict": "VERIFIED",
                            "schema_valid": True,
                            "criteria_sha256": crit_sha,
                            "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                            "consumption_eligibility": [{
                                "member_id": "mem-X",
                                "structure_sha256": sha_x,
                                "criteria_sha256": crit_sha,
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "ELIGIBLE",
                                "reason": "rerun_green",
                                "output_name": "x2.cif",
                            }],
                        },
                        published_by_name={"x2.cif": art_new},
                        settlement_event_id=ev2,
                    )

                # Old ref, new ref, direct SHA, and cache reuse ALL stay CONTRADICTED with ORIGINAL receipt & reason!
                for check_ref in (art_old["artifact_ref"], art_new["artifact_ref"]):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_blk:
                        consumption_gate.check_artifact_consumable(
                            conn, rid, check_ref, consumer_capability="eval-macrocycle-interface-developability@3", consumption_path="direct_artifact_ref",
                        )
                    self.assertEqual(e_blk.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")
                    self.assertEqual(e_blk.exception.details["blocking_reason"], "chiral_inversion_4_of_8")
                    self.assertEqual(e_blk.exception.details["receipt_artifact_ref"], "gxa_orig_rej_receipt")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_cache:
                    consumption_gate.check_cache_reuse_consumable(
                        conn, rid,
                        source_node={"node_id": "n_launder", "job_id": "gxj_ok_2", "result_ref": art_new["artifact_ref"]},
                        consumer_capability="eval-macrocycle-interface-developability@3",
                        input_refs=[art_new["artifact_ref"]],
                    )
                self.assertEqual(e_cache.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")

                # 7B. Missing-ref UNASSESSED -> unrelated attachment stays UNASSESSED -> valid original supplement
                #     grants ELIGIBLE at T2 while T1 replay stays UNASSESSED!
                cif_y = _make_single_chain_cif(work / "conf_y.cif", "ACDEFGHIKM")
                sha_y = _sha256_file(cif_y)
                art_y = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jy", rel_path="y.cif", src=cif_y, kind="mmcif_structure", job_id="gxj_y_unass")
                with store.transaction(conn, transaction_owner="Test1C", operation="g7_unass", run_id=rid) as tx:
                    ev_t1 = store.append_event(tx, run_id=rid, kind="job.transition", actor="gx", subject_kind="job", subject_id="gxj_y_unass", new_state="SUCCEEDED", payload={})
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id="gxj_y_unass", capability="apnovo-motif-scaffold@4",
                        receipt_artifact_ref="gxa_y_rec1", receipt_sha256="3" * 64,
                        receipt_doc={
                            "overall_scientific_verdict": "UNASSESSED",
                            "schema_valid": True,
                            "criteria_sha256": crit_sha,
                            "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                            "consumption_eligibility": [{
                                "member_id": "mem-Y",
                                "structure_sha256": sha_y,
                                "criteria_sha256": crit_sha,
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "INELIGIBLE_UNASSESSED",
                                "reason": "missing_motif_reference",
                                "missing_dimensions": ["motif_geometry"],
                                "verified_dimensions": ["backbone_layout"],
                                "output_name": "y.cif",
                            }],
                        },
                        published_by_name={"y.cif": art_y},
                        settlement_event_id=ev_t1,
                    )
                # At T1 -> UNASSESSED (blocked)
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_t1:
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art_y["artifact_ref"], consumer_capability="eval-protein-binder-standard@3", consumption_path="direct_artifact_ref", through_event=ev_t1,
                    )
                self.assertEqual(e_t1.exception.details["eligibility_status"], "INELIGIBLE_UNASSESSED")

                # Unrelated supplement (missing_dimensions still unresolved / unverified green-light without motif_geometry) -> STILL UNASSESSED!
                with store.transaction(conn, transaction_owner="Test1C", operation="g7_bad_supp", run_id=rid) as tx:
                    ev_bad_supp = store.append_event(tx, run_id=rid, kind="job.transition", actor="gx", subject_kind="job", subject_id="gxj_y_bad_supp", new_state="SUCCEEDED", payload={})
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id="gxj_y_bad_supp", capability="apnovo-motif-scaffold@4",
                        receipt_artifact_ref="gxa_y_rec_unrel", receipt_sha256="4" * 64,
                        receipt_doc={
                            "overall_scientific_verdict": "UNASSESSED",
                            "schema_valid": True,
                            "criteria_sha256": crit_sha,
                            "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                            "consumption_eligibility": [{
                                "member_id": "mem-Y",
                                "structure_sha256": sha_y,
                                "criteria_sha256": crit_sha,
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "ELIGIBLE",
                                "reason": "unrelated_note_only",
                                "missing_dimensions": [],
                                "verified_dimensions": ["unrelated_text_check"],  # Does NOT verify missing `motif_geometry`!
                                "output_name": "y.cif",
                            }],
                        },
                        published_by_name={"y.cif": art_y},
                        settlement_event_id=ev_bad_supp,
                    )
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_unrel:
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art_y["artifact_ref"], consumer_capability="eval-protein-binder-standard@3", consumption_path="direct_artifact_ref", through_event=ev_bad_supp,
                    )
                self.assertEqual(e_unrel.exception.details["eligibility_status"], "INELIGIBLE_UNASSESSED")

                # Valid supplement verifying `motif_geometry` on the EXACT same object/criteria/purpose -> ELIGIBLE at T2!
                with store.transaction(conn, transaction_owner="Test1C", operation="g7_good_supp", run_id=rid) as tx:
                    ev_t2 = store.append_event(tx, run_id=rid, kind="job.transition", actor="gx", subject_kind="job", subject_id="gxj_y_good_supp", new_state="SUCCEEDED", payload={})
                    consumption_gate.record_receipt_and_eligibility(
                        tx, run_id=rid, job_id="gxj_y_good_supp", capability="apnovo-motif-scaffold@4",
                        receipt_artifact_ref="gxa_y_rec_good", receipt_sha256="5" * 64,
                        receipt_doc={
                            "overall_scientific_verdict": "VERIFIED",
                            "schema_valid": True,
                            "criteria_sha256": crit_sha,
                            "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                            "consumption_eligibility": [{
                                "member_id": "mem-Y",
                                "structure_sha256": sha_y,
                                "criteria_sha256": crit_sha,
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "ELIGIBLE",
                                "reason": "motif_geometry_verified",
                                "missing_dimensions": [],
                                "verified_dimensions": ["motif_geometry", "backbone_layout"],
                                "output_name": "y.cif",
                            }],
                        },
                        published_by_name={"y.cif": art_y},
                        settlement_event_id=ev_t2,
                    )
                ok_t2 = consumption_gate.check_artifact_consumable(
                    conn, rid, art_y["artifact_ref"], consumer_capability="eval-protein-binder-standard@3", consumption_path="direct_artifact_ref", through_event=ev_t2,
                )
                self.assertTrue(ok_t2["eligible"])
                # Replaying at earlier T1 STILL returns INELIGIBLE_UNASSESSED (immutable history)!
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_t1_again:
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art_y["artifact_ref"], consumer_capability="eval-protein-binder-standard@3", consumption_path="direct_artifact_ref", through_event=ev_t1,
                    )
                self.assertEqual(e_t1_again.exception.details["eligibility_status"], "INELIGIBLE_UNASSESSED")
            finally:
                conn.close()

    # ==================================================================
    # Group 8: EC3@3 contradictory rows order-invariance + UNKNOWN lineage
    #          + left/right criteria SHA mismatch + structure SHA mismatch
    # ==================================================================
    def test_08_ec3_v3_contradictory_rows_order_invariance_and_unknown_lineage_criteria_mismatch(self) -> None:
        af2_cif = PORTABLE / "7zkr/af2_egsl.cif"
        btz_cif = PORTABLE / "7zkr/boltz2_egsl.cif"
        ts_p = PORTABLE / "7zkr/target-spec.json"
        af2_sha, btz_sha, ts_sha = _sha256_file(af2_cif), _sha256_file(btz_cif), _sha256_file(ts_p)

        with tempfile.TemporaryDirectory(prefix="gx-1c-g8-") as td:
            work = Path(td)
            crit_p = work / "criteria.json"
            crit_p.write_text(json.dumps({
                "schema": "gx.evaluation_criteria/2",
                "target_id": "7ZKR",
                "dimensions": {"inter_model_consensus": {"max_inter_model_rmsd_angstrom": 2.0}},
            }), encoding="utf-8")
            crit_sha = _sha256_file(crit_p)

            row_pass = {
                "candidate_id": "cand-pass",
                "member_id": "cand-pass",
                "canonical_entity_key": "head_tail:EGSLGLEEESTY",
                "sequence": "EGSLGLEEESTY",
                "structure": {"format": "mmcif", "sha256": af2_sha},
                "evaluation_lineage": {"target_spec_sha256": ts_sha, "evaluation_criteria_sha256": crit_sha},
                "lineage_chain": [{"capability": "rfd4-macrocycle-design@1"}, {"capability": "af2-macrocycle-cofold-eval@1"}],
                "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.1},
                "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True, "chemical_identity_verdict": "PASS"},
            }
            row_rej = {
                **row_pass,
                "candidate_id": "cand-rej",
                "member_id": "cand-rej",
                "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 3.5},
                "verdicts": {"overall_verdict": "REJECTED", "passed_all": False, "chemical_identity_verdict": "PASS"},
            }
            row_btz = {
                "candidate_id": "cand-btz",
                "member_id": "cand-btz",
                "canonical_entity_key": "head_tail:EGSLGLEEESTY",
                "sequence": "EGSLGLEEESTY",
                "structure": {"format": "mmcif", "sha256": btz_sha},
                "evaluation_lineage": {"target_spec_sha256": ts_sha, "evaluation_criteria_sha256": crit_sha},
                "lineage_chain": [{"capability": "rfd4-macrocycle-design@1"}, {"capability": "macrocycle-boltz2-cofold-eval@5"}],
                "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.2},
                "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True, "chemical_identity_verdict": "PASS"},
            }

            # 8A. Swapped contradictory row order -> 100% IDENTICAL CLI output & exit code, NEVER promotes!
            c1_fwd, c1_rev, c2_p = work / "c1_fwd.json", work / "c1_rev.json", work / "c2.json"
            base_c1 = {"schema": "gx.candidate_cohort/4", "target_id": "7ZKR", "produced_by": {"capability": "af2-macrocycle-cofold-eval@1"}}
            c1_fwd.write_text(json.dumps({**base_c1, "candidates": [row_pass, row_rej]}), encoding="utf-8")
            c1_rev.write_text(json.dumps({**base_c1, "candidates": [row_rej, row_pass]}), encoding="utf-8")
            c2_p.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4", "target_id": "7ZKR",
                "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
                "candidates": [row_btz],
            }), encoding="utf-8")

            outs = []
            rcs = []
            for tag, c1 in (("fwd", c1_fwd), ("rev", c1_rev)):
                od = work / f"ec3_{tag}"
                p = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(EC3_V3_SCRIPT),
                        "--primary-cohort", str(c1), "--secondary-cohort", str(c2_p),
                        "--primary-structure", str(af2_cif), "--secondary-structure", str(btz_cif),
                        "--target-spec", str(ts_p), "--evaluation-criteria", str(crit_p),
                        "--out", str(od),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                rcs.append(p.returncode)
                outs.append((od / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(rcs[0], rcs[1])
            self.assertEqual(rcs[0], 0)
            self.assertEqual(outs[0], outs[1])  # 100% byte-identical!
            rep = json.loads(outs[0])
            self.assertEqual(rep["promotable"], 0)
            self.assertNotEqual(rep["consensus_disposition"], "CONSENSUS_PROMOTABLE")

            # 8B. UNKNOWN generator lineage (AF2 + Boltz with lineage_chain=[]) AND unknown evaluator family
            #     (using identical cif so RMSD=0.0 <= 2.0) -> UNASSESSED, NEVER CONSENSUS_PROMOTABLE!
            for tag_unk, cap1, cap2 in (
                ("unk_gen", "af2-macrocycle-cofold-eval@1", "macrocycle-boltz2-cofold-eval@5"),
                ("unk_eval", "custom-unknown-tool@1", "another-unknown-tool@1"),
            ):
                c_unk_1, c_unk_2 = work / f"c_{tag_unk}_1.json", work / f"c_{tag_unk}_2.json"
                c_unk_1.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4", "target_id": "7ZKR",
                    "produced_by": {"capability": cap1},
                    "candidates": [{**row_pass, "lineage_chain": []}],
                }), encoding="utf-8")
                c_unk_2.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4", "target_id": "7ZKR",
                    "produced_by": {"capability": cap2},
                    "candidates": [{**row_pass, "structure": {"format": "mmcif", "sha256": af2_sha}, "lineage_chain": []}],
                }), encoding="utf-8")
                od_unk = work / f"ec3_{tag_unk}"
                p_unk = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(EC3_V3_SCRIPT),
                        "--primary-cohort", str(c_unk_1), "--secondary-cohort", str(c_unk_2),
                        "--primary-structure", str(af2_cif), "--secondary-structure", str(af2_cif),
                        "--target-spec", str(ts_p), "--evaluation-criteria", str(crit_p),
                        "--out", str(od_unk),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p_unk.returncode, 0, p_unk.stderr)
                rep_unk = json.loads((od_unk / "consensus-verdict.json").read_text(encoding="utf-8"))
                self.assertEqual(rep_unk["promotable"], 0)
                self.assertEqual(rep_unk["consensus_disposition"], "UNASSESSED")

            # 8C. Left/right criteria SHA mismatch -> NEVER CONSENSUS_PROMOTABLE!
            c_crit_mis = work / "c_crit_mis.json"
            c_crit_mis.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4", "target_id": "7ZKR",
                "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
                "candidates": [{
                    **row_btz,
                    "structure": {"format": "mmcif", "sha256": af2_sha},
                    "evaluation_lineage": {"target_spec_sha256": ts_sha, "evaluation_criteria_sha256": "deadbeef" * 8},
                }],
            }), encoding="utf-8")
            c1_clean = work / "c1_clean.json"
            c1_clean.write_text(json.dumps({**base_c1, "candidates": [row_pass]}), encoding="utf-8")
            od_mis = work / "ec3_crit_mis"
            p_mis = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(EC3_V3_SCRIPT),
                    "--primary-cohort", str(c1_clean), "--secondary-cohort", str(c_crit_mis),
                    "--primary-structure", str(af2_cif), "--secondary-structure", str(af2_cif),
                    "--target-spec", str(ts_p), "--evaluation-criteria", str(crit_p),
                    "--out", str(od_mis),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(p_mis.returncode, 0, p_mis.stderr)
            rep_mis = json.loads((od_mis / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_mis["promotable"], 0)
            self.assertNotEqual(rep_mis["consensus_disposition"], "CONSENSUS_PROMOTABLE")

    # ==================================================================
    # Group 9: Single-source-of-truth molecule adjudication + REPORT.md
    #          + result.json + Gate 11 tamper check + single-model positive
    # ==================================================================
    def test_09_single_source_molecule_adjudication_report_gate11_and_single_model_positive(self) -> None:
        # 9A. Counterexample A: Single-model ACDEFGHK -> 0 promotable across all 4 places!
        study_a, work_a = _open_fresh_study(
            self,
            run_key="p1c-g9-single",
            goal="为靶点设计大环肽并按双模冻结标准评估。",
            feature_flags={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
        )
        assets_a = ArtifactService(study_a.conn)
        crit_p = work_a / "criteria.json"
        crit_p.write_text(json.dumps({
            "schema": "gx.evaluation_criteria/2",
            "dimensions": {
                "pose_preservation": {"max_pose_rmsd_angstrom": 2.0},
                "inter_model_consensus": {"max_inter_model_rmsd_angstrom": 2.0},
            },
        }), encoding="utf-8")
        crit_art = _publish_file(study_a.conn, assets_a, run_id=study_a.run_id, namespace=f"{study_a.run_id}/in", rel_path="criteria.json", src=crit_p, kind="gx_evaluation_criteria", origin="INGEST")
        _seed_job_for_settle(
            study_a.conn, assets_a, run_id=study_a.run_id, job_id="gxj_g9a_btz",
            capability_id="macrocycle-boltz2-cofold-eval", capability_version="5",
            admission_inputs=[], outputs_contract=[], staging_dir=work_a / "s1" / "out", status="SUCCEEDED",
        )
        coh_a = work_a / "coh_a.json"
        coh_a.write_text(json.dumps({
            "schema": "gx.candidate_cohort/4",
            "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
            "candidates": [{
                "candidate_id": "ACDEFGHK",
                "canonical_entity_key": "head_tail:ACDEFGHK",
                "sequence": "ACDEFGHK",
                "evaluation_lineage": {"evaluation_criteria_sha256": crit_art["sha256"]},
                "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.2},
                "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
            }],
        }), encoding="utf-8")
        _publish_file(study_a.conn, assets_a, run_id=study_a.run_id, namespace=f"{study_a.run_id}/jobs/gxj_g9a_btz", rel_path="candidate-cohort.json", src=coh_a, kind="gx_candidate_cohort", job_id="gxj_g9a_btz")

        vis_a = [m["artifact_ref"] for m in study_a.brief(study_a.lead)["materials"]]
        study_a.call(study_a.lead, "gx_close_run", {
            "conclusion": "探索性提名 ACDEFGHK 作为下一轮双模补测首选。",
            "evidence_refs": vis_a,
            "unresolved": ["仅完成 Boltz-2 单模，尚未完成正交双模验证。"],
            "stop_reason": "SCIENTIFIC_COMPLETION",
        }, "g9a-close")
        v6_jobs.advance(study_a.conn, study_a.run_id)
        exp_a = research_report.export(study_a.conn, study_a.run_id, work_a, {"test": True})
        res_a = json.loads(Path(exp_a["result"]).read_text(encoding="utf-8"))
        md_a = Path(exp_a["report"]).read_text(encoding="utf-8")

        self.assertEqual(res_a["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")
        self.assertEqual(res_a["promotable_candidates"], [])
        self.assertEqual(res_a["evidence_table"]["summary_facts"]["promotable_candidates"], [])
        self.assertEqual(res_a["grounded_presentation"]["promotable_candidates"], [])
        self.assertIn("可晋级候选数：0", md_a)

        # Gate 11 offline tamper check: detects tampered promotable_candidates & passes clean result!
        g11_ok = evidence_audit_closeout.verify_gate11_snapshot_integrity(
            study_a.conn, study_a.run_id, claimed_result=res_a, through_event=res_a["closure"]["closed_event"],
        )
        self.assertTrue(g11_ok["integrity_ok"])
        self.assertFalse(g11_ok["tamper_detected"])

        tampered = {**res_a, "promotable_candidates": ["ACDEFGHK"]}
        g11_bad = evidence_audit_closeout.verify_gate11_snapshot_integrity(
            study_a.conn, study_a.run_id, claimed_result=tampered, through_event=res_a["closure"]["closed_event"],
        )
        self.assertTrue(g11_bad["tamper_detected"])
        self.assertFalse(g11_bad["integrity_ok"])

        # 9B. Counterexample B: Dual-model BOTH pass reference pose RMSD (MET), BUT EC3=UNMET (10.0 A > 2.0 A) -> 0 promotable!
        study_b, work_b = _open_fresh_study(
            self,
            run_key="p1c-g9-ec3unmet",
            goal="Evaluate dual-model macrocycle consensus.",
            feature_flags={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
        )
        assets_b = ArtifactService(study_b.conn)
        crit_b = _publish_file(study_b.conn, assets_b, run_id=study_b.run_id, namespace=f"{study_b.run_id}/in", rel_path="criteria.json", src=crit_p, kind="gx_evaluation_criteria", origin="INGEST")
        for jid, cid, cver in (
            ("gxj_g9b_btz", "macrocycle-boltz2-cofold-eval", "5"),
            ("gxj_g9b_af2", "af2-macrocycle-cofold-eval", "1"),
            ("gxj_g9b_ec3", "eval-macrocycle-orthogonal-consensus", "3"),
        ):
            _seed_job_for_settle(
                study_b.conn, assets_b, run_id=study_b.run_id, job_id=jid,
                capability_id=cid, capability_version=cver,
                admission_inputs=[], outputs_contract=[], staging_dir=work_b / jid / "out", status="SUCCEEDED",
            )
        for jid, cap in (("gxj_g9b_btz", "macrocycle-boltz2-cofold-eval@5"), ("gxj_g9b_af2", "af2-macrocycle-cofold-eval@1")):
            cp = work_b / f"{jid}.json"
            cp.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "produced_by": {"capability": cap},
                "candidates": [{
                    "candidate_id": "EGSLGLEEESTY",
                    "canonical_entity_key": "head_tail:EGSLGLEEESTY",
                    "sequence": "EGSLGLEEESTY",
                    "structure": {"sha256": ("1" if jid == "gxj_g9b_btz" else "2") * 64},
                    "evaluation_lineage": {"evaluation_criteria_sha256": crit_b["sha256"], "target_spec_sha256": "3"*64},
                    "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.1},
                    "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                }],
            }), encoding="utf-8")
            _publish_file(study_b.conn, assets_b, run_id=study_b.run_id, namespace=f"{study_b.run_id}/jobs/{jid}", rel_path="candidate-cohort.json", src=cp, kind="gx_candidate_cohort", job_id=jid)

        ec3_p = work_b / "ec3_unmet.json"
        ec3_p.write_text(json.dumps({
            "schema": "gx.eval_card_consensus/3",
            "evaluation_criteria_sha256": crit_b["sha256"],
            "molecules": [{
                "canonical_entity_key": "head_tail:EGSLGLEEESTY",
                "sequence": "EGSLGLEEESTY",
                "target_spec_sha256": "3"*64,
                "primary_structure_sha256": "1"*64,
                "secondary_structure_sha256": "2"*64,
                "direct_inter_model_ligand_rmsd_angstrom": 10.03,
                "inter_model_rmsd_threshold_angstrom": 2.0,
                "inter_model_rmsd_status": "UNMET",
                "consensus_disposition": "CONSENSUS_REJECTED",
            }],
        }), encoding="utf-8")
        _publish_file(study_b.conn, assets_b, run_id=study_b.run_id, namespace=f"{study_b.run_id}/jobs/gxj_g9b_ec3", rel_path="consensus-verdict.json", src=ec3_p, kind="json_report", job_id="gxj_g9b_ec3")

        vis_b = [m["artifact_ref"] for m in study_b.brief(study_b.lead)["materials"]]
        study_b.call(study_b.lead, "gx_close_run", {
            "conclusion": "Both models passed reference pose individually but inter-model consensus failed (10.03 A > 2.0 A).",
            "evidence_refs": vis_b,
            "unresolved": ["Inter-model ligand RMSD exceeded 2.0 A."],
            "stop_reason": "SCIENTIFIC_COMPLETION",
        }, "g9b-close")
        v6_jobs.advance(study_b.conn, study_b.run_id)
        exp_b = research_report.export(study_b.conn, study_b.run_id, work_b, {"test": True})
        res_b = json.loads(Path(exp_b["result"]).read_text(encoding="utf-8"))
        md_b = Path(exp_b["report"]).read_text(encoding="utf-8")

        self.assertEqual(res_b["molecule_adjudications"][0]["molecule_verdict"], "UNMET")
        self.assertEqual(res_b["promotable_candidates"], [])
        self.assertEqual(res_b["evidence_table"]["summary_facts"]["promotable_candidates"], [])
        self.assertIn("0 candidates satisfied", md_b)

        # 9C. Positive control: legitimate single-model exploratory task declaring min_independent_architectures=1!
        with tempfile.TemporaryDirectory(prefix="gx-1c-g9c-") as td_c:
            work_c = Path(td_c)
            conn_c, assets_c = _open_temp_db(work_c)
            try:
                rid_c = "gxr_1c_g9c"
                _seed_run(conn_c, rid_c)
                crit_1m = work_c / "crit_1m.json"
                crit_1m.write_text(json.dumps({
                    "schema": "gx.evaluation_criteria/2",
                    "min_independent_architectures": 1,
                    "task_mode": "single_model_exploratory",
                    "dimensions": {"pose_preservation": {"max_pose_rmsd_angstrom": 2.0}},
                }), encoding="utf-8")
                c1m_art = _publish_file(conn_c, assets_c, run_id=rid_c, namespace=f"{rid_c}/in", rel_path="crit_1m.json", src=crit_1m, kind="gx_evaluation_criteria", origin="INGEST")
                _seed_job_for_settle(conn_c, assets_c, run_id=rid_c, job_id="gxj_1m", capability_id="macrocycle-boltz2-cofold-eval", capability_version="5", admission_inputs=[], outputs_contract=[], staging_dir=work_c / "s" / "out", status="SUCCEEDED")
                coh_1m = work_c / "coh_1m.json"
                coh_1m.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
                    "candidates": [{
                        "candidate_id": "EXPLORE1",
                        "canonical_entity_key": "head_tail:EXPLORE1",
                        "sequence": "EXPLORE1",
                        "evaluation_lineage": {"evaluation_criteria_sha256": c1m_art["sha256"]},
                        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.15},
                        "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                    }],
                }), encoding="utf-8")
                _publish_file(conn_c, assets_c, run_id=rid_c, namespace=f"{rid_c}/jobs/gxj_1m", rel_path="candidate-cohort.json", src=coh_1m, kind="gx_candidate_cohort", job_id="gxj_1m")
                ev_c = evidence_audit_closeout.build_evidence_table(conn_c, rid_c)
                self.assertEqual(ev_c["molecule_adjudications"][0]["molecule_verdict"], "PROMOTABLE")
                self.assertEqual(ev_c["molecule_adjudications"][0]["candidate"], "EXPLORE1")
                self.assertIsNone(ev_c["molecule_adjudications"][0]["target_spec_sha256"])
                self.assertTrue(ev_c["summary_facts"]["promotable_candidates_scope_required"])
                self.assertEqual(ev_c["summary_facts"]["promotable_candidates"], [])
            finally:
                conn_c.close()

    # ==================================================================
    # Group 10: Criteria lock (CRITERIA_UNRESOLVED) + strict through_event
    #           replay for EC4@3 finishing after T
    # ==================================================================
    def test_10_criteria_lock_and_strict_through_event_replay_ec4_v3(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c-g10-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c_g10"
                _seed_run(conn, rid)
                # 10A. Evaluation cites a missing criteria SHA ("dead..."*8); later a brand-new LOOSER criteria
                #      (max_pose_rmsd_angstrom: 10.0) is published -> old measurement MUST stay UNASSESSED (never MET!)
                _seed_job_for_settle(conn, assets, run_id=rid, job_id="gxj_g10_af2", capability_id="af2-macrocycle-cofold-eval", capability_version="1", admission_inputs=[], outputs_contract=[], staging_dir=work / "s1" / "out", status="SUCCEEDED")
                coh_old = work / "coh_old.json"
                coh_old.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "produced_by": {"capability": "af2-macrocycle-cofold-eval@1"},
                    "candidates": [{
                        "candidate_id": "LOCKED1",
                        "canonical_entity_key": "head_tail:LOCKED1",
                        "sequence": "LOCKED1",
                        "evaluation_lineage": {"evaluation_criteria_sha256": "deadbeef" * 8},
                        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 3.5},
                        "verdicts": {"overall_verdict": "REJECTED", "passed_all": False},
                    }],
                }), encoding="utf-8")
                _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/gxj_g10_af2", rel_path="candidate-cohort.json", src=coh_old, kind="gx_candidate_cohort", job_id="gxj_g10_af2")

                # Append brand-new looser criteria (10.0 A!)
                loose_crit = work / "loose_crit.json"
                loose_crit.write_text(json.dumps({
                    "schema": "gx.evaluation_criteria/2",
                    "dimensions": {"pose_preservation": {"max_pose_rmsd_angstrom": 10.0}},
                }), encoding="utf-8")
                _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/in", rel_path="loose_crit.json", src=loose_crit, kind="gx_evaluation_criteria", origin="INGEST")

                # 10B. Start EC4@3 BEFORE event T (job.transition RUNNING), capture T, then settle EC4@3 AFTER T!
                _seed_job_for_settle(conn, assets, run_id=rid, job_id="gxj_g10_ec4", capability_id="eval-macrocycle-interface-developability", capability_version="3", admission_inputs=[], outputs_contract=[], staging_dir=work / "s2" / "out", status="RUNNING")
                with store.transaction(conn, transaction_owner="Test1C", operation="ec4_start", run_id=rid) as tx:
                    ev_T = store.append_event(
                        tx, run_id=rid, kind="job.transition", actor="gx",
                        subject_kind="job", subject_id="gxj_g10_ec4",
                        prev_state="SUBMITTED", new_state="RUNNING", payload={},
                    )

                snap_T_before = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_T)
                self.assertFalse(snap_T_before["ec4_independence"]["executed"])
                self.assertEqual(snap_T_before["ec4_independence"]["status"], "UNASSESSED")
                pose_rec = snap_T_before["evaluation_records"][0]["metrics"][0]
                self.assertEqual(pose_rec["status"], "UNASSESSED")
                self.assertIn("CRITERIA_UNRESOLVED", pose_rec.get("note", ""))

                # Now complete EC4@3 AFTER event T!
                ec4_rep = work / "ec4_rep.json"
                ec4_rep.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "produced_by": {"capability": "eval-macrocycle-interface-developability@3"},
                    "candidates": [{
                        "candidate_id": "LOCKED1",
                        "canonical_entity_key": "head_tail:LOCKED1",
                        "sequence": "LOCKED1",
                        "scores": [{"metric": "dG_separated", "value": -24.0, "unit": "REU"}],
                        "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                    }],
                }), encoding="utf-8")
                _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/gxj_g10_ec4", rel_path="ec4-report.json", src=ec4_rep, kind="ec4_developability_report", job_id="gxj_g10_ec4")
                with store.transaction(conn, transaction_owner="Test1C", operation="ec4_done", run_id=rid) as tx:
                    tx.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id='gxj_g10_ec4'")
                    ev_T2 = store.append_event(
                        tx, run_id=rid, kind="job.transition", actor="gx",
                        subject_kind="job", subject_id="gxj_g10_ec4",
                        prev_state="RUNNING", new_state="SUCCEEDED", payload={},
                    )

                # Replay at T MUST remain byte-identical and keep EC4 UNASSESSED!
                snap_T_after = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_T)
                self.assertEqual(snap_T_after["evidence_table_digest"], snap_T_before["evidence_table_digest"])
                self.assertFalse(snap_T_after["ec4_independence"]["executed"])
                self.assertEqual(snap_T_after["ec4_independence"]["status"], "UNASSESSED")

                # Replay at T2 sees EC4 executed, while missing-criteria LOCKED1 STILL stays UNASSESSED!
                snap_T2 = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_T2)
                self.assertTrue(snap_T2["ec4_independence"]["executed"])
                self.assertEqual(snap_T2["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")
            finally:
                conn.close()

    # ==================================================================
    # Group 11: Empty-set (`candidates=[]` & all-rejected) join zero-wait
    #           convergence + healthy branch + Verifier contradiction coalescing
    # ==================================================================
    def test_11_empty_set_join_zero_wait_convergence_and_contradiction_verifier_coalescing(self) -> None:
        study, work = _open_fresh_study(
            self,
            run_key="p1c-g11-empty-join",
            goal="Verify empty-set join convergence with zero wait.",
        )
        conn = study.conn
        rid = study.run_id
        assets = ArtifactService(conn)
        now = clock.now_iso()

        # Seed 2 confirmed empty-set upstream cohorts: (1) candidates=[], (2) all members rejected
        for tag, cand_list, elig_st, reason in (
            ("native_empty", [], consumption_gate.NATIVE_EMPTY_STATUS, "native_empty_cohort_zero_candidates"),
            ("all_rej", [{"candidate_id": "bad-1", "member_id": "bad-1", "sequence": "ACDE"}], "INELIGIBLE_REJECTED", "all_members_rejected"),
        ):
            jid_u = f"gxj_g11_{tag}"
            _seed_job_for_settle(conn, assets, run_id=rid, job_id=jid_u, capability_id="macrocycle-stage1-filter", capability_version="7", admission_inputs=[], outputs_contract=[], staging_dir=work / tag / "out", status="SUCCEEDED")
            cp = work / f"{tag}.json"
            cp.write_text(json.dumps({"schema": "gx.candidate_cohort/4", "candidates": cand_list}), encoding="utf-8")
            cart = _publish_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_u}", rel_path="candidate-cohort.json", src=cp, kind="gx_candidate_cohort", job_id=jid_u)
            with store.transaction(conn, transaction_owner="Test1C", operation=f"seed_{tag}", run_id=rid) as tx:
                consumption_gate.record_receipt_and_eligibility(
                    tx, run_id=rid, job_id=jid_u, capability="macrocycle-stage1-filter@7",
                    receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj([tag]),
                    receipt_doc={
                        "overall_scientific_verdict": "VERIFIED" if not cand_list else "REJECTED",
                        "schema_valid": True,
                        "layer3_coordinate_recomputation": {"total_chiral_inversions": 0, "total_receptor_mutations": 0},
                        "consumption_eligibility": [{
                            "member_id": "__empty_cohort__" if not cand_list else "bad-1",
                            "structure_sha256": cart["sha256"],
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                            "eligibility_status": elig_st,
                            "reason": reason,
                            "output_name": "candidate-cohort.json",
                        }],
                    },
                    published_by_name={"candidate-cohort.json": cart},
                )
            # Both MUST raise UpstreamEmptySkip when bound from upstream node (and ConsumptionEligibilityBlocked on direct ref)!
            with self.assertRaises(consumption_gate.UpstreamEmptySkip) as e_skip:
                consumption_gate.check_artifact_consumable(
                    conn, rid, cart["artifact_ref"],
                    consumer_capability="eval-protein-binder-standard@3",
                    consumption_path="default_result_ref",
                    upstream_node_id=f"n_up_{tag}",
                )
            self.assertIn(e_skip.exception.details["empty_set_kind"], ("NATIVE_EMPTY_COHORT", "ALL_MEMBERS_REJECTED"))
            with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                consumption_gate.check_artifact_consumable(
                    conn, rid, cart["artifact_ref"],
                    consumer_capability="eval-protein-binder-standard@3",
                    consumption_path="direct_artifact_ref",
                )

        # Seed a real research_join (`mode="all"`) across 3 branches:
        #   - port_healthy: settled via REAL JobService._settle with sealed manifest & published `candidate-cohort.json`
        #   - port_native_empty: SKIPPED_UPSTREAM_EMPTY
        #   - port_all_rejected: SKIPPED_UPSTREAM_EMPTY
        healthy_bytes = json.dumps({
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "g11-healthy",
            "target_id": "G11",
            "produced_by": {"capability": "macrocycle-stage1-filter@7", "env_id": "control-plane-python", "randomness": {"mode": "deterministic"}},
            "candidates": [{"candidate_id": "ok-1", "member_id": "ok-1", "sequence": "ACDEFGHK", "chemistry": "head_to_tail_amide", "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True}}],
            "denominators": {"generated": 1, "evaluated": 1, "passed": 1, "promotable": 1, "rejected": 0},
        }).encode("utf-8")
        settled_h = _run_real_job_settle(
            conn, assets, run_id=rid, job_id="gxj_g11_healthy",
            capability_id="macrocycle-stage1-filter", capability_version="7",
            admission_inputs=[],
            outputs_contract=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            staged_files={"candidate-cohort.json": healthy_bytes},
        )
        self.assertEqual(settled_h["status"], "SUCCEEDED")
        h_ref = conn.execute(
            "SELECT artifact_ref FROM artifacts WHERE job_id='gxj_g11_healthy' AND rel_path='files/candidate-cohort.json'"
        ).fetchone()[0]

        dec_row = conn.execute("SELECT decision_ref, task_id FROM v6_decisions WHERE run_id=? LIMIT 1", (rid,)).fetchone()
        if dec_row is None:
            vis0 = [m["artifact_ref"] for m in study.brief(study.lead)["materials"]]
            study.call(study.lead, "gx_decide_revision", {
                "decision": {
                    "mode": "amend",
                    "rationale": "Open branch for empty-set join test.",
                    "evidence_refs": vis0,
                    "ops": [{"op": "open_branch", "branch": "local:bg11", "hypothesis": "Empty-set join test", "budget_limits": {"job_submissions": 5}}],
                }
            }, "g11-seed-dec")
            dec_row = conn.execute("SELECT decision_ref, task_id FROM v6_decisions WHERE run_id=? LIMIT 1", (rid,)).fetchone()
        dec_ref = dec_row[0]

        with store.transaction(conn, transaction_owner="Test1C", operation="seed_join_nodes", run_id=rid) as tx:
            tx.execute("INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)", ("br_g11", rid, dec_ref, "{}"))
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("n_healthy", rid, "br_g11", 1, dec_ref, json.dumps({"op": "add_node", "capability": "macrocycle-stage1-filter@7"}), "op_h", "SUCCEEDED", "gxj_g11_healthy", h_ref),
            )
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("n_empty_native", rid, "br_g11", 1, dec_ref, json.dumps({"op": "add_node", "capability": "eval-protein-binder-standard@3"}), "op_en", "SKIPPED_UPSTREAM_EMPTY", None, None),
            )
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("n_empty_rej", rid, "br_g11", 1, dec_ref, json.dumps({"op": "add_node", "capability": "eval-protein-binder-standard@3"}), "op_er", "SKIPPED_UPSTREAM_EMPTY", None, None),
            )
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("n_real_fail", rid, "br_g11", 1, dec_ref, json.dumps({"op": "add_node", "capability": "eval-protein-binder-standard@3"}), "op_rf", "BLOCKED", None, None),
            )

        # Register real `mode="all"` join across healthy + both SKIPPED_UPSTREAM_EMPTY branches -> SATISFIED immediately (0 wait)!
        j_ok = research_joins.register(conn, rid, {
            "key": "g11-join-ok",
            "question": "Converge healthy branch with confirmed empty-set branches.",
            "mode": "all",
            "ports": [
                {"slot": "healthy", "required": True, "alternatives": [{"node_id": "n_healthy", "output_name": "candidate-cohort.json"}]},
                {"slot": "empty_native", "required": True, "alternatives": [{"node_id": "n_empty_native", "output_name": "protein-binder-eval.json"}]},
                {"slot": "empty_rej", "required": True, "alternatives": [{"node_id": "n_empty_rej", "output_name": "protein-binder-eval.json"}]},
            ],
        })
        self.assertEqual(j_ok["state"], "SATISFIED")
        self.assertTrue(j_ok["outcome"]["converged_with_empty_branches"])
        self.assertEqual(sorted(j_ok["outcome"]["empty_settled_ports"]), ["empty_native", "empty_rej"])

        # Contrast: real BLOCKED/incomplete branch MUST converge to UNREACHABLE (NOT silent SATISFIED!)
        j_fail = research_joins.register(conn, rid, {
            "key": "g11-join-fail",
            "question": "Real blocked branch must remain UNREACHABLE.",
            "mode": "all",
            "ports": [
                {"slot": "healthy", "required": True, "alternatives": [{"node_id": "n_healthy", "output_name": "candidate-cohort.json"}]},
                {"slot": "blocked", "required": True, "alternatives": [{"node_id": "n_real_fail", "output_name": "protein-binder-eval.json"}]},
            ],
        })
        self.assertEqual(j_fail["state"], "UNREACHABLE")

        # Close run cleanly -> 0 Verifier wakeups on normal zero-pass!
        study.next_actor("run")
        vis_f = [m["artifact_ref"] for m in study.brief(study.lead)["materials"]]
        close_rec = study.call(study.lead, "gx_close_run", {
            "conclusion": "Healthy branch completed while confirmed empty-set branches converged with 0 GPU waste.",
            "evidence_refs": vis_f,
            "unresolved": ["Empty branches produced 0 passing candidates."],
            "stop_reason": "SCIENTIFIC_COMPLETION",
        }, "g11-close")
        self.assertEqual(close_rec["task_status"], "ACCEPTED")
        ver_events = conn.execute("SELECT count(*) FROM events WHERE run_id=? AND kind LIKE '%verifier%'", (rid,)).fetchone()[0]
        self.assertEqual(ver_events, 0)

        # Verifier contradiction coalescing: 3 members with SAME unknown root cause + snapshot_digest -> 1 wakeup,
        # suspending ONLY the disputed purpose; deterministic zero-pass -> 0 wakeups!
        coal_zero = evidence_audit_closeout.coalesce_contradiction_verifier_triggers(
            [{"root_cause": "empty_cohort", "known_deterministic": True, "changes_formal_conclusion": False, "member_id": "m1", "disputed_purpose": "formal_promotion"}],
            snapshot_digest="snap_abc",
        )
        self.assertEqual(coal_zero["verifier_wakeup_count"], 0)

        coal_3 = evidence_audit_closeout.coalesce_contradiction_verifier_triggers(
            [
                {"root_cause": "unexplained_orig_coord_conflict", "known_deterministic": False, "changes_formal_conclusion": True, "member_id": "m1", "disputed_purpose": "formal_promotion", "disputed_claim": "claim_1", "evidence_refs": ["gxa_1"]},
                {"root_cause": "unexplained_orig_coord_conflict", "known_deterministic": False, "changes_formal_conclusion": True, "member_id": "m2", "disputed_purpose": "formal_promotion", "disputed_claim": "claim_1", "evidence_refs": ["gxa_2"]},
                {"root_cause": "unexplained_orig_coord_conflict", "known_deterministic": False, "changes_formal_conclusion": True, "member_id": "m3", "disputed_purpose": "formal_promotion", "disputed_claim": "claim_1", "evidence_refs": ["gxa_3"]},
            ],
            snapshot_digest="snap_xyz",
        )
        self.assertEqual(coal_3["verifier_wakeup_count"], 1)
        self.assertFalse(coal_3["global_run_paused"])
        wk = coal_3["wakeups"][0]
        self.assertEqual(wk["affected_members"], ["m1", "m2", "m3"])
        self.assertEqual(wk["suspended_purposes"], ["formal_promotion"])
        self.assertTrue(wk["unaffected_branches_continue"])
        self.assertEqual(wk["verifier_mode"], "read_only")

    # ==================================================================
    # Group 12: Production DesignCharter Run 1->Run 2 + v6_native 3-sibling
    #           RSI isolation + legacy SQLite NOT NULL rebuild + literature
    #           fast-path + RSI shadow non-interference + default & formal flags
    # ==================================================================
    def test_12_production_design_charter_rsi_3siblings_legacy_migration_lit_fastpath_and_flags(self) -> None:
        work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gx-1c-g12-")))
        charter_db = work / "shared_site_charters.db"
        os.environ["GX_CHARTER_ARCHIVE_PATH"] = str(charter_db)

        # 12A. Production Run 1 -> gx_close_run auto-archives with 0 tokens / 0 wait -> Run 2 retrieves via brief & catalog!
        run1, _ = _open_fresh_study(self, run_key="p1c-g12-run1", goal="为 GABARAP 设计头尾环肽结合体。")
        vis1 = [m["artifact_ref"] for m in run1.brief(run1.lead)["materials"]]
        close1 = run1.call(run1.lead, "gx_close_run", {
            "conclusion": "Run 1 closed cleanly to archive pointer charter.",
            "evidence_refs": vis1,
            "unresolved": ["Follow-up run pending."],
            "stop_reason": "SCIENTIFIC_COMPLETION",
        }, "g12-r1-close")
        self.assertIn("charter_archived", close1)
        self.assertTrue(close1["charter_archived"]["archived"])
        self.assertEqual(close1["charter_archived"]["tokens_used"], 0)
        self.assertEqual(close1["charter_archived"]["wait_ms"], 0)
        self.assertEqual(close1["charter_archived"]["promotion_status"], "archived_candidate")
        self.assertTrue(charter_db.is_file())

        # Graceful archive unavailability deferral + idempotent backfill
        bad_dir = work / "unwritable_dir_as_file"
        bad_dir.write_text("blocker", encoding="utf-8")
        def_res = design_charter.archive_on_closeout(run1.conn, run1.run_id, site_archive_path=bad_dir / "nested" / "charters.db")
        self.assertIsNotNone(def_res)
        self.assertEqual(def_res["status"], "DEFERRED_ARCHIVE_UNAVAILABLE")
        self.assertEqual(def_res["wait_ms"], 0)
        bf_res = design_charter.backfill_archived_charters_from_closeout(run1.conn, run1.run_id, site_archive_path=work / "backfilled.db")
        self.assertTrue(bf_res["archived"])
        self.assertIsNotNone(bf_res["backfilled_from_event_id"])

        # Run 2 automatically retrieves Run 1's archived charter in opening brief AND gx_query_catalog!
        run2, _ = _open_fresh_study(self, run_key="p1c-g12-run2", goal="为新靶点设计头尾环肽结合体。")
        brief2 = run2.brief(run2.lead)
        self.assertIn("archived_charter_references", brief2)
        self.assertTrue(any(c["source_run_id"] == run1.run_id for c in brief2["archived_charter_references"]))
        self.assertTrue(all(c["advisory_only"] and not c["governs_current_run"] for c in brief2["archived_charter_references"]))
        cat2 = run2.call(run2.lead, "gx_query_catalog", {"kind": "all", "query": "环肽", "limit": 5}, "g12-r2-cat")
        self.assertIn("archived_charter_references", cat2)
        self.assertTrue(any(c["source_run_id"] == run1.run_id for c in cat2["archived_charter_references"]))

        # 12B. Legacy SQLite NOT NULL migration on `rsi_outcomes` -> writing NULL (UNKNOWN) succeeds with 0 errors!
        legacy_rsi_db = work / "legacy_site_rsi.db"
        lconn = sqlite3.connect(str(legacy_rsi_db))
        lconn.executescript("""
            CREATE TABLE rsi_experiences (
                experience_id TEXT NOT NULL, experience_version INTEGER NOT NULL,
                kind TEXT NOT NULL, status TEXT NOT NULL,
                capability_id TEXT NOT NULL, capability_version TEXT NOT NULL,
                handoff_edge TEXT, applicability_json TEXT NOT NULL,
                hint_title TEXT NOT NULL, hint_body TEXT NOT NULL, macro_spec_json TEXT,
                source_run_id TEXT NOT NULL, source_failed_job_id TEXT, source_recovery_job_id TEXT,
                explicit_retry_link_verified INTEGER NOT NULL DEFAULT 0,
                chain_integrity_verified INTEGER NOT NULL DEFAULT 0,
                distinct_runs INTEGER NOT NULL DEFAULT 1,
                distinct_original_objects INTEGER NOT NULL DEFAULT 1,
                derived_same_origin_samples INTEGER NOT NULL DEFAULT 0,
                verifier_explanation TEXT, controls_verified_json TEXT, retract_reason TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (experience_id, experience_version)
            );
            CREATE TABLE rsi_exposures (
                exposure_id TEXT PRIMARY KEY, experience_id TEXT NOT NULL, experience_version INTEGER NOT NULL,
                run_id TEXT NOT NULL, task_ref TEXT NOT NULL, seat_scope TEXT NOT NULL,
                capability_version TEXT NOT NULL, rollout_mode TEXT NOT NULL,
                displayed_to_seat INTEGER NOT NULL DEFAULT 0, matched_conditions_json TEXT NOT NULL,
                exposed_at TEXT NOT NULL
            );
            CREATE TABLE rsi_outcomes (
                exposure_id TEXT PRIMARY KEY, experience_id TEXT NOT NULL, experience_version INTEGER NOT NULL,
                run_id TEXT NOT NULL, task_ref TEXT NOT NULL,
                first_valid_dispatch_succeeded INTEGER,
                recovery_rounds INTEGER NOT NULL DEFAULT 0,
                legitimate_input_false_blocks INTEGER NOT NULL DEFAULT 0,
                final_artifact_accepted INTEGER NOT NULL DEFAULT 0,
                linked_event_ids_json TEXT NOT NULL DEFAULT '[]',
                recorded_at TEXT NOT NULL
            );
        """)
        now = clock.now_iso()
        lconn.execute(
            "INSERT INTO rsi_experiences VALUES('tp_g12', 1, 'ToolPrior', 'active', 'mpnn-sequence-design', 'mpnn-sequence-design@3', "
            "NULL, '{}', 'Specify designable chain', 'Supply explicit binder_chain on multi-chain structures.', NULL, "
            "'gxr_src', 'gxj_f', 'gxj_r', 1, 1, 2, 2, 0, 'ok', '{}', NULL, ?, ?)",
            (now, now),
        )
        lconn.execute(
            "INSERT INTO rsi_exposures VALUES('exp_leg_1', 'tp_g12', 1, 'gxr_leg', 'task_leg', 'run', 'mpnn-sequence-design@3', 'shadow', 0, '{}', ?)",
            (now,),
        )
        lconn.commit()
        lconn.close()

        rsi_store = cross_run_rsi.SiteRsiStore(legacy_rsi_db)
        # Writing NULL for both legitimate_input_false_blocks AND final_artifact_accepted MUST NOT raise IntegrityError!
        out_leg = rsi_store.record_outcome_from_run_events(
            exposure_id="exp_leg_1",
            first_valid_dispatch_succeeded=True,
            recovery_rounds=0,
            legitimate_input_false_blocks=None,
            final_artifact_accepted=None,
            linked_event_ids=[1],
        )
        self.assertIsNone(out_leg["legitimate_input_false_blocks"])
        self.assertEqual(out_leg["legitimate_input_false_blocks_status"], "UNKNOWN")
        self.assertIsNone(out_leg["final_artifact_accepted"])
        self.assertEqual(out_leg["scientific_acceptance_status"], "UNKNOWN")

        # 12C. Production v6_native 3-sibling RSI isolation + shadow non-interference!
        cif_2c = _make_two_chain_cif(work / "g12_complex.cif", "ACDEFGHIKL", "MNKQRSTVWY")
        ts_2c = work / "g12_ts.json"
        ts_2c.write_text(json.dumps({
            "schema": "gx.target_spec/2",
            "target_id": "G12",
            "hotspot_origin": "researcher_explicit",
            "entities": [
                {"chain": "A", "role": "target", "molecule": "protein", "sequence": "ACDEFGHIKL"},
                {"chain": "B", "role": "binder", "molecule": "protein", "sequence": "MNKQRSTVWY"},
            ],
        }), encoding="utf-8")

        def _run_shadow_check(run_key: str, rsi_enabled: bool):
            st, _ = _open_fresh_study(
                self, run_key=run_key, goal="Design binder sequences on chain B.",
                input_files=[{"path": str(cif_2c), "role": "structure"}, {"path": str(ts_2c), "role": "target_spec"}],
                extra_spec={"capabilities": ["mpnn-sequence-design@3"]},
                feature_flags={
                    upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True,
                    upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True,
                    upgrade_flags.FLAG_CROSS_RUN_RSI: rsi_enabled,
                    "rsi_mode": "shadow",
                    "site_rsi_db_path": str(legacy_rsi_db),
                },
            )
            q_res = st.call(st.lead, "gx_query_catalog", {"kind": "method", "reference": "mpnn-sequence-design@3"}, f"{run_key}-q")
            br = st.brief(st.lead)
            mats = {m["role"]: m["artifact_ref"] for m in br["materials"]}
            dec = st.call(st.lead, "gx_decide_revision", {
                "decision": {
                    "mode": "amend",
                    "rationale": "Dispatch 3 sibling MPNN@3 nodes.",
                    "evidence_refs": list(mats.values()),
                    "ops": [
                        {"op": "open_branch", "branch": "local:b1", "hypothesis": "3 siblings"},
                        {"op": "add_node", "branch": "local:b1", "node": "local:n1", "question": "MPNN sibling 1", "capability": "mpnn-sequence-design@3", "inputs": [mats["structure"], mats["target_spec"]], "parameters": {"num_sequences": 2, "sampling_temp": 0.1, "weights": "vanilla", "seed": 1}},
                        {"op": "add_node", "branch": "local:b1", "node": "local:n2", "question": "MPNN sibling 2", "capability": "mpnn-sequence-design@3", "inputs": [mats["structure"], mats["target_spec"]], "parameters": {"num_sequences": 2, "sampling_temp": 0.1, "weights": "vanilla", "seed": 2}},
                        {"op": "add_node", "branch": "local:b1", "node": "local:n3", "question": "MPNN sibling 3", "capability": "mpnn-sequence-design@3", "inputs": [mats["structure"], mats["target_spec"]], "parameters": {"num_sequences": 2, "sampling_temp": 0.1, "weights": "vanilla", "seed": 3}},
                    ],
                },
            }, f"{run_key}-dec")
            return st, q_res, dec

        st_off, q_off, dec_off = _run_shadow_check("p1c-g12-off", False)
        st_shd, q_shd, dec_shd = _run_shadow_check("p1c-g12-shd", True)
        # Shadow mode NEVER injects hints and NEVER alters routing or dispatch!
        self.assertNotIn("rsi_hints", q_shd)
        self.assertEqual(
            [op["spec"]["capability"] for op in dec_off["resolved_ops"] if op["spec"]["op"] == "add_node"],
            [op["spec"]["capability"] for op in dec_shd["resolved_ops"] if op["spec"]["op"] == "add_node"],
        )

        # Verify 3 DISTINCT node-level exposures minted in `rsi_exposures` (NEVER merged into 1!)
        sconn = sqlite3.connect(str(legacy_rsi_db))
        sconn.row_factory = sqlite3.Row
        exps = sconn.execute("SELECT * FROM rsi_exposures WHERE run_id=? ORDER BY node_ref", (st_shd.run_id,)).fetchall()
        sconn.close()
        self.assertEqual(len(exps), 3)
        self.assertEqual(len({e["node_ref"] for e in exps if e["node_ref"]}), 3)
        self.assertTrue(all(e["displayed_to_seat"] == 0 for e in exps))

        # Settle the 3 siblings:
        #   n1: verified pass -> accepted=True
        #   n2: fails then retries via p0_node_retry_links & verified pass -> recovery_rounds=1, accepted=True
        #   n3: SUCCEEDED technically, but receipt CONTRADICTED -> accepted=False, scientific_rejection_detected=True
        aliases = dec_shd["aliases"]
        n1, n2, n3 = aliases["local:n1"], aliases["local:n2"], aliases["local:n3"]
        assets_s = ArtifactService(st_shd.conn)
        dummy_out = work / "dummy_out.json"
        dummy_out.write_text('{"schema":"gx.candidate_cohort/4","candidates":[]}', encoding="utf-8")
        with store.transaction(st_shd.conn, transaction_owner="Test1C", operation="settle_3sib", run_id=st_shd.run_id) as tx:
            consumption_gate.ensure_tables(tx)
            for idx, (nid, jid, st_str, rec_v) in enumerate((
                (n1, "gxj_sib1", "SUCCEEDED", "VERIFIED"),
                (n2, "gxj_sib2_f", "FAILED", None),
                (n3, "gxj_sib3", "SUCCEEDED", "CONTRADICTED"),
            )):
                tx.execute(
                    "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (f"gxa_s_in_{idx}", st_shd.run_id, f"{st_shd.run_id}/in", f"in_{idx}.json", "input_manifest", "0" * 64, 2, 1, now),
                )
                tx.execute(
                    "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (f"gxa_s_out_{idx}", st_shd.run_id, f"{st_shd.run_id}/out", f"out_{idx}.json", "gx_candidate_cohort", "1" * 64, 2, 1, now),
                )
                tx.execute(
                    "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, idempotency_key, "
                    "submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, preflight_json, side_effect_status, timeout_seconds, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (jid, st_shd.run_id, "mpnn-sequence-design", "3", "control-plane-python", st_str, f"ik_{jid}", "{}", "LOCAL_SUBPROCESS", f"gxa_s_in_{idx}", "{}", "{}", "NONE", 60, now),
                )
                tx.execute("UPDATE v6_nodes SET status=?, job_id=?, result_ref=? WHERE node_id=?", (st_str, jid, f"gxa_s_out_{idx}" if st_str == "SUCCEEDED" else None, nid))
                store.append_event(tx, run_id=st_shd.run_id, kind="v6.node.settled", actor="gx", subject_kind="node", subject_id=nid, new_state=st_str, payload={"node_id": nid, "job_id": jid})
                if rec_v is not None:
                    tx.execute(
                        "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_sha256, overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, operator_version, summary_json, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (jid, st_shd.run_id, "mpnn-sequence-design@3", f"{idx}" * 64, rec_v, 1, 0, 49 if rec_v == "CONTRADICTED" else 0, sm.OPERATOR_VERSION, "{}", now),
                    )
            # Explicit retry node for n2
            tx.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, preflight_json, side_effect_status, timeout_seconds, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_sib2_ok", st_shd.run_id, "mpnn-sequence-design", "3", "control-plane-python", "SUCCEEDED", "ik_sib2_ok", "{}", "LOCAL_SUBPROCESS", "gxa_s_in_1", "{}", "{}", "NONE", 60, now),
            )
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("gxn_sib2_retry", st_shd.run_id, aliases["local:b1"], 1, dec_shd["decision_ref"], json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@3"}), "op_r2", "SUCCEEDED", "gxj_sib2_ok", "gxa_s_out_1"),
            )
            store.append_event(tx, run_id=st_shd.run_id, kind="v6.node.settled", actor="gx", subject_kind="node", subject_id="gxn_sib2_retry", new_state="SUCCEEDED", payload={"node_id": "gxn_sib2_retry", "job_id": "gxj_sib2_ok"})
            tx.execute(
                "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_sha256, overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, operator_version, summary_json, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_sib2_ok", st_shd.run_id, "mpnn-sequence-design@3", "9" * 64, "VERIFIED", 1, 0, 0, sm.OPERATOR_VERSION, "{}", now),
            )
            cross_run_rsi.record_retry_link(tx, run_id=st_shd.run_id, node_id="gxn_sib2_retry", retry_of_node_id=n2, retry_of_job_id="gxj_sib2_f", recovery_kind="explicit_retry", chain_integrity_verified=True)

        rec_3 = {r["node_ref"]: r for r in rsi_store.reconcile_outcomes_from_run_db(st_shd.conn, st_shd.run_id)}
        self.assertEqual(len(rec_3), 3)
        self.assertTrue(rec_3[n1]["final_artifact_accepted"])
        self.assertEqual(rec_3[n1]["recovery_rounds"], 0)
        self.assertTrue(rec_3[n2]["final_artifact_accepted"])
        self.assertEqual(rec_3[n2]["recovery_rounds"], 1)
        self.assertFalse(rec_3[n2]["first_valid_dispatch_succeeded"])
        self.assertFalse(rec_3[n3]["final_artifact_accepted"])
        self.assertTrue(rec_3[n3]["scientific_rejection_detected"])
        self.assertTrue(rec_3[n3]["technical_execution_succeeded"])

        # 12D. Literature node with PDB attachment -> 0 coordinate scans, 0 schema scans, RSI scientific acceptance N/A;
        #      re-binding that SAME PDB attachment to a governed structural port without verification -> HARD-BLOCKED!
        conn_lit, assets_lit = _open_temp_db(work / "lit_state")
        try:
            rid_lit = "gxr_1c_g12_lit"
            _seed_run(conn_lit, rid_lit)
            jid_lit = "gxj_1c_g12_arxiv"
            sci_verification.reset_settle_verification_stats()
            settled_lit = _run_real_job_settle(
                conn_lit, assets_lit, run_id=rid_lit, job_id=jid_lit,
                capability_id="arxiv-fetch", capability_version="1",
                admission_inputs=[],
                outputs_contract=[
                    {"name": "paper.txt", "kind": "text_report", "required": True},
                    {"name": "supplement_6ben.pdb", "kind": "literature_attachment", "required": False},
                ],
                staged_files={
                    "paper.txt": b"ArXiv summary mentioning 6BEN and NaN.\n",
                    "supplement_6ben.pdb": (PORTABLE / "6ben/6BEN.cif").read_bytes(),
                },
            )
            self.assertEqual(settled_lit["status"], "SUCCEEDED")
            stats_lit = sci_verification.get_settle_verification_stats()
            self.assertEqual(stats_lit["fast_path_skips"], 1)
            self.assertEqual(stats_lit["verified_jobs"], 0)
            self.assertEqual(stats_lit["coordinate_files_scanned"], 0)
            self.assertEqual(stats_lit["schema_docs_checked"], 0)

            pdb_ref = conn_lit.execute(
                "SELECT artifact_ref FROM artifacts WHERE job_id=? AND rel_path='files/supplement_6ben.pdb'", (jid_lit,)
            ).fetchone()[0]

            # RSI evaluates literature node as scientific_acceptance_applicable=False (`NOT_APPLICABLE`)!
            ev_lit = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn_lit, rid_lit, capability="arxiv-fetch@1", job_id=jid_lit, result_ref=pdb_ref
            )
            self.assertFalse(ev_lit["applicable"])
            self.assertEqual(ev_lit["status"], "NOT_APPLICABLE")
            self.assertIsNone(ev_lit["accepted"])

            # Re-binding that unverified literature PDB attachment into a governed structural port -> HARD-BLOCKED!
            with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as e_lit_blk:
                consumption_gate.check_artifact_consumable(
                    conn_lit, rid_lit, pdb_ref,
                    consumer_capability="af2-macrocycle-cofold-eval@1",
                    consumption_path="direct_artifact_ref",
                )
            self.assertEqual(e_lit_blk.exception.details["eligibility_status"], "INELIGIBLE_UNASSESSED")
        finally:
            conn_lit.close()

        # 12E. Verify default-off vs formal-on routing & flag matrix boundary + CONTRACT_DIGEST immutable invariant
        from gx_core.p0 import version_routing
        scope_mpnn_only_v1 = {
            "enabled": {"mpnn-sequence-design@1"},
            "selectable": {},
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        # Both default (formal=False) and formal (formal=True) block quarantined mpnn@1 for unpinned new tasks!
        for formal_flag in (False, True):
            r_unp, _, ref_reason, r_rec = version_routing.resolve_with_receipt(
                "mpnn-sequence-design", scope_mpnn_only_v1,
                flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: formal_flag},
            )
            self.assertIsNone(r_unp)
            self.assertEqual(ref_reason, "no_verified_default_version")
            self.assertEqual(r_rec["resolution_source"], "quarantined_unverified_refused")
            # Explicit @1 pin still works under BOTH configs (replay invariant)
            r_pin, _, ref_pin, pin_rec = version_routing.resolve_with_receipt(
                "mpnn-sequence-design@1", scope_mpnn_only_v1,
                flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: formal_flag},
            )
            self.assertEqual(r_pin, "mpnn-sequence-design@1")
            self.assertIsNone(ref_pin)
            self.assertEqual(pin_rec["resolution_source"], "explicit_pin")

        # Isolated scope exposing ONLY candidate_newer_version with compatibility_confirmed=False:
        #   formal=True refuses single-visible-version shortcut; formal=False keeps legacy single-version behavior!
        iso_override = {
            "synthetic-isolated-cap": {
                "candidate_newer_version": "synthetic-isolated-cap@2",
                "legacy_verified_version": "synthetic-isolated-cap@1",
                "compatibility_confirmed": False,
                "gaps": ["missing_fixed_receptor_check"],
            }
        }
        iso_scope = {
            "enabled": {"synthetic-isolated-cap@2"},
            "selectable": {},
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        r_def, _, err_def, rec_def = version_routing.resolve_with_receipt(
            "synthetic-isolated-cap", iso_scope,
            routing_overrides=iso_override,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: False},
        )
        r_frm, _, err_frm, rec_frm = version_routing.resolve_with_receipt(
            "synthetic-isolated-cap", iso_scope,
            routing_overrides=iso_override,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertEqual(r_def, "synthetic-isolated-cap@2")
        self.assertIsNone(err_def)
        self.assertIsNone(r_frm)
        self.assertEqual(err_frm, "no_verified_default_version")
        self.assertIn("missing_fixed_receptor_check", rec_frm["gap_report"]["gaps"])

        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450",
        )


if __name__ == "__main__":
    unittest.main()
