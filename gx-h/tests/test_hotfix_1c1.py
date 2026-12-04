"""GX Hotfix 1C.1 (V2) targeted release regression test suite.

Covers all four focused hotfix areas plus the three strict refinement boundaries:
1. Linear proteins omitting optional chemistry (e.g. 1QYS) are NEVER misflagged as cyclic closure
   failures, while explicit cyclic requirements lacking closure/conn are still blocked.
2. Known native plugin outputs (`Rosetta@3`, `AP.Novo@4`, `RFD4`) pass Draft 2020-12 via local
   handoff validation views WITHOUT touching `science_io.schema.json` or archived raw bytes, and
   `Rosetta@3`'s `chemistry={"kind":"complex"}` stays `"complex"` scientifically (not rewritten to
   permanent `"linear"`). Non-allowlisted plugins still fail strict schema validation.
3. Strict single-candidate isolation:
   - Single-member mismatched `structure_sha256` is blocked (`INELIGIBLE_CONTRADICTED`, no fallback).
   - Mixed batch with healthy `A` + SHA-mismatched or coordinate-less `B` keeps `A` `ELIGIBLE`
     (zero cross-contamination) and physically slices formal downstream to `A` ONLY while diagnostic
     read-only retains `A+B`, NEVER using outer cohort file SHA to pass coordinate-less `B`.
4. Boltz@5 receipt self-consistency by cyclization mechanism & real `criteria_sha256` recording:
   - `head_to_tail_amide` with `cyclic_period == N > 0` matching length allows `parsed_bonds == []`
     (combined with Layer 3 coordinate closure check);
   - non-head-to-tail cyclic (`sidechain_lactam`/`disulfide`) or `cyclic_period == 0` requires non-empty
     `parsed_bonds`;
   - empty `parsed_chains` and receipt-vs-coordinate residue conflicts (`LYS/DLE` vs `6BEN` `DAR/GLN`)
     are strictly blocked;
   - bound frozen `criteria_sha256` is persisted into `p0_consumption_eligibility_log`.
5. Explicit `through_event` / `criteria_sha256` consumption queries strictly filter and NEVER fall
   back to legacy `p0_consumption_eligibility` projections.
6. `evidence_audit_closeout` EC3 ingestion downgrades missing `criteria_sha256` / `structure_sha256`
   or same-molecule borrowed conformer SHA to `UNASSESSED` (0 promotable), preserving measured refutations.
7. `cross_run_rsi` member/artifact-level acceptance distinguishes healthy `A` from bad `B` from the
   same job (shadow mode).
8. `version_routing` isolates active new-run single-node explicit trial (`Stage-1@5`) from sibling
   bare-capability requests (which still resolve to `@7`), preserving historical replay pins.
9. Non-molecular tasks (literature survey) with evidence-table flag on preserve native research
   summary without molecular-promotion boilerplate; `macrocycle-design-playbook@2.1.0` verified & routed.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
PORTABLE = GX_H / "tests/fixtures/phase1_portable"
for _p in (str(ROOT), str(GX_H)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, registry, storage
from gx_core.context import Ctx, Principal
from gx_core.domain import clock, ids
from gx_core.jobs import runner as runner_mod
from gx_core.jobs.service import JobService
from gx_core.p0 import (
    catalog_index,
    consumption_gate,
    cross_run_rsi,
    evidence_audit_closeout,
    handoff_adapters,
    research_page,
    schema as p0_schema,
    sci_verification,
    upgrade_flags,
    version_routing,
)
from gx_core.persistence import store

EXPECTED_CONTRACT_DIGEST = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"
BEN_TRUE_RESIDUES = ["DAR", "GLN", "DPR", "DGN", "ARG", "DGL", "PRO", "GLN"]
BOLTZ_SCHEMA_PIN = "a3547d35c5ef858aaf8f324677b6f091c96a1a2d04abb0121f8d5c159c18785e"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _open_temp_db(tmp_dir: Path) -> tuple[sqlite3.Connection, ArtifactService]:
    os.environ["GX_STATE_DIR"] = str(tmp_dir)
    conn = store.connect(tmp_dir / "gx.db")
    store.migrate(conn)
    p0_schema.install(conn)
    return conn, ArtifactService(conn)


def _seed_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    flags: dict | None = None,
    historical_replay: bool = False,
    status: str = "ACTIVE",
) -> None:
    now = clock.now_iso()
    inp = {
        "inputs": {
            "historical_replay": historical_replay,
            "feature_flags": flags or {},
            "p0_spec": {"historical_replay": historical_replay, "feature_flags": flags or {}},
        }
    }
    with store.transaction(conn, transaction_owner="Test1C1", operation="seed_run", run_id=run_id) as tx:
        tx.execute(
            "INSERT OR IGNORE INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, "
            "inputs_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, "proj_1c1", "Hotfix 1C.1 test run", status, "research", "6.2.4", json.dumps(inp), now, now),
        )


SELFTEST_MANIFEST = GX_H / "adapters/local/selftest/manifests/selftest.json"


def _register_raw_capability(
    conn: sqlite3.Connection,
    *,
    capability_id: str,
    capability_version: str,
    outputs_contract: list[dict],
) -> str:
    row = conn.execute(
        "SELECT manifest_sha256 FROM capabilities WHERE capability_id=? AND version=?",
        (capability_id, capability_version),
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    ctx = Ctx(conn=conn, principal=Principal(subject="test1c1", scope="operator"), tool="tests")
    environments.register(
        conn,
        {"env_id": "control-plane-python", "kind": "SYSTEM_BINARY", "python_executable": sys.executable},
        actor="test1c1",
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


def _settle_raw_job(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    *,
    run_id: str,
    tag: str,
    capability_id: str,
    capability_version: str,
    outputs_files: dict[str, tuple[Path, str, str]],
    input_pins: list[dict] | None = None,
) -> tuple[str, dict[str, str], dict]:
    """Run real `JobService._settle` end-to-end on staged files and return `(job_id, refs_by_name, receipt)`."""
    out_contract = [
        {"name": name, "kind": kind, "media_type": media, "required": True}
        for name, (_, kind, media) in outputs_files.items()
    ]
    manifest_sha = _register_raw_capability(
        conn, capability_id=capability_id, capability_version=capability_version, outputs_contract=out_contract
    )
    jid = f"gxj_1c1_{tag}"
    store_root = Path(os.path.realpath(storage.store_dir(conn)))
    staging_rel = f"staging/{jid}"
    staging_dir = store_root / staging_rel
    staging_dir.mkdir(parents=True, exist_ok=True)
    for name, (src_path, _, _) in outputs_files.items():
        dst = staging_dir / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)

    now = clock.now_iso()
    in_art = assets.publish_bytes(
        namespace=f"{run_id}/jobs/{jid}", rel_path="input_manifest.json",
        kind="input_manifest", data=json.dumps({"inputs": list(input_pins or [])}).encode("utf-8"),
        media_type="application/json", provenance={}, run_id=run_id, actor="test1c1", origin="INGEST",
    )
    cap_ver = f"{capability_id}@{capability_version}"
    submit_intent = {
        "capability_id": capability_id,
        "capability_version": cap_ver,
        "manifest_sha256": manifest_sha,
        "outputs": out_contract,
    }
    admission = {
        "job_id": jid,
        "run_id": run_id,
        "capability": {"id": capability_id, "version": capability_version, "sha256": manifest_sha},
        "inputs": list(input_pins or []),
        "outputs": out_contract,
    }
    with store.transaction(conn, transaction_owner="Test1C1", operation="seed_job", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
            "preflight_json, side_effect_status, timeout_seconds, staging_ref, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                jid, run_id, capability_id, capability_version, "control-plane-python", "RUNNING",
                f"ik_{jid}", json.dumps(submit_intent), "LOCAL_SUBPROCESS", in_art.artifact_ref,
                "{}", "{}", "APPLIED", 60, staging_rel, now,
            ),
        )
        tx.execute(
            "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256) VALUES(?,?,?)",
            (jid, json.dumps(admission), ids.sha256_of_obj(admission)),
        )
    js = JobService(conn, actor="test1c1")
    row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
    js._settle(row, {"result": runner_mod.RESULT_EXITED, "started": True, "exit_code": 0, "wall_seconds": 0.05})

    refs = {}
    for r in conn.execute("SELECT rel_path, artifact_ref FROM artifacts WHERE job_id=? AND published=1", (jid,)).fetchall():
        rp = str(r["rel_path"])
        refs[rp] = r["artifact_ref"]
        if rp.startswith("files/"):
            refs[rp[len("files/"):]] = r["artifact_ref"]
    rec_row = conn.execute(
        "SELECT overall_scientific_verdict, receipt_artifact_ref, summary_json "
        "FROM p0_sci_verification_receipts WHERE job_id=?",
        (jid,),
    ).fetchone()
    assert rec_row is not None, f"Missing scientific receipt for {jid}"
    rec_meta = assets.describe(rec_row["receipt_artifact_ref"])
    receipt = json.loads(assets.read_bytes(rec_row["receipt_artifact_ref"], expected_sha256=rec_meta["sha256"]).decode("utf-8"))
    return jid, refs, receipt


def _minimal_v4_candidate(
    mid: str,
    *,
    rel_path: str | None,
    sha256: str | None,
    chemistry: object = "linear",
    overall_verdict: str = "STAGE1_PASSED",
    criteria_sha256: str | None = None,
) -> dict:
    cand: dict = {
        "member_id": mid,
        "candidate_id": mid,
        "sequence": "DIQMTQSPSS",
        "length": 10,
        "verdicts": {"overall_verdict": overall_verdict},
        "provenance_routes": [{"stage": "generation", "capability": "test-cap@1"}],
    }
    if chemistry is not None:
        cand["chemistry"] = chemistry
    if rel_path is not None or sha256 is not None:
        s_obj: dict = {}
        if rel_path is not None:
            s_obj["artifact_ref"] = rel_path
            s_obj["format"] = "mmcif"
        if sha256 is not None:
            s_obj["sha256"] = sha256
        cand["structure"] = s_obj
    if criteria_sha256:
        cand["evaluation_lineage"] = {"evaluation_criteria_sha256": criteria_sha256}
    return cand


class TestHotfix1C1(unittest.TestCase):
    def test_01_linear_protein_omitted_chemistry_not_misflagged_as_cyclic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t1-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_linear"
                _seed_run(conn, rid)
                qys = PORTABLE / "1qys/1qys.cif"
                qys_sha = _sha256_file(qys)
                # Publish single-chain TargetSpec without cyclic constraints (linear protein 1QYS QC)
                qys_ts_raw = json.loads((PORTABLE / "1qys/1qys_target_spec.json").read_text(encoding="utf-8"))
                qys_ts_single = {
                    **qys_ts_raw,
                    "entities": [e for e in qys_ts_raw["entities"] if e.get("chain") == "A"],
                }
                ts_bytes = json.dumps(qys_ts_single).encode("utf-8")
                ts_art = assets.publish_bytes(
                    namespace=f"{rid}/inputs", rel_path="target-spec.json",
                    kind="gx_target_spec", data=ts_bytes, media_type="application/json",
                    provenance={}, run_id=rid, actor="test1c1", origin="BACKEND",
                )
                # 1A. Standalone 1qys.cif with NO cohort chemistry declared at all -> MUST NOT default to cyclic!
                _, refs_raw, rec_raw = _settle_raw_job(
                    conn, assets, run_id=rid, tag="linear_omitted_chem",
                    capability_id="protein-qc-eval", capability_version="1",
                    outputs_files={
                        "1qys.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                    },
                    input_pins=[{"role": "target_spec", "artifact_ref": ts_art.artifact_ref, "sha256": ts_art.sha256}],
                )
                self.assertEqual(rec_raw["overall_scientific_verdict"], "VERIFIED", rec_raw)
                srep_raw = rec_raw["layer3_coordinate_recomputation"]["structures"][0]
                self.assertFalse(srep_raw["cyclic_required"])
                self.assertEqual(srep_raw["resolved_chemistry"], "linear")
                self.assertEqual(srep_raw["closure"]["verdict"], "NOT_APPLICABLE_LINEAR")
                v_raw = consumption_gate.check_artifact_consumable(
                    conn, rid, refs_raw["1qys.cif"],
                    consumer_capability="rosetta-interface-filter@3",
                    consumption_path="direct_artifact_ref",
                )
                self.assertTrue(v_raw["eligible"])

                # 1B. Linear cohort with explicit TargetSpec -> VERIFIED / ELIGIBLE
                cohort = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "linear-1qys",
                    "target_id": "1QYS",
                    "produced_by": {"capability": "protein-qc-eval@2", "env_id": "control-plane-python", "randomness": {"mode": "deterministic", "seed": None}},
                    "candidates": [_minimal_v4_candidate("qys_wt", rel_path="1qys.cif", sha256=qys_sha, chemistry="linear")],
                    "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1, "stage_counts": []},
                    "limitations": "Linear protein QC test cohort.",
                }
                coh_path = work / "cohort_linear.json"
                coh_path.write_text(json.dumps(cohort), encoding="utf-8")

                _, refs, receipt = _settle_raw_job(
                    conn, assets, run_id=rid, tag="linear_ok",
                    capability_id="protein-qc-eval", capability_version="2",
                    outputs_files={
                        "1qys.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                        "candidate-cohort.json": (coh_path, "gx_candidate_cohort", "application/json"),
                    },
                    input_pins=[{"role": "target_spec", "artifact_ref": ts_art.artifact_ref, "sha256": ts_art.sha256}],
                )
                self.assertEqual(receipt["overall_scientific_verdict"], "VERIFIED", receipt)
                srep = receipt["layer3_coordinate_recomputation"]["structures"][0]
                self.assertFalse(srep["cyclic_required"])
                self.assertEqual(srep["resolved_chemistry"], "linear")
                self.assertEqual(srep["closure"]["verdict"], "NOT_APPLICABLE_LINEAR")
                v_ok = consumption_gate.check_artifact_consumable(
                    conn, rid, refs["1qys.cif"],
                    consumer_capability="rosetta-interface-filter@3",
                    consumption_path="direct_artifact_ref",
                )
                self.assertTrue(v_ok["eligible"])

                # Counterexample: when a single-chain linear protein explicitly declares `head_to_tail_amide`
                # cyclic closure (no receptor lock so chain A is the evaluated peptide/monomer),
                # lacking closure/struct_conn MUST still be rejected (`REJECTED`, blocked)!
                cohort_cyc = dict(cohort)
                cohort_cyc["candidates"] = [
                    _minimal_v4_candidate("qys_fake_cyc", rel_path="1qys.cif", sha256=qys_sha, chemistry="head_to_tail_amide")
                ]
                coh_cyc_path = work / "cohort_cyc.json"
                coh_cyc_path.write_text(json.dumps(cohort_cyc), encoding="utf-8")
                _, refs_c, receipt_c = _settle_raw_job(
                    conn, assets, run_id=rid, tag="linear_explicit_cyc_fail",
                    capability_id="protein-qc-eval", capability_version="2",
                    outputs_files={
                        "1qys.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                        "candidate-cohort.json": (coh_cyc_path, "gx_candidate_cohort", "application/json"),
                    },
                    input_pins=[],
                )
                self.assertEqual(receipt_c["overall_scientific_verdict"], "REJECTED", receipt_c)
                self.assertTrue(receipt_c["layer3_coordinate_recomputation"]["structures"][0]["cyclic_required"])
                self.assertEqual(receipt_c["layer3_coordinate_recomputation"]["structures"][0]["closure"]["verdict"], "FAIL")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, refs_c["1qys.cif"],
                        consumer_capability="rosetta-interface-filter@3",
                        consumption_path="direct_artifact_ref",
                    )
            finally:
                conn.close()

    def test_02_known_plugin_handoff_adapters_preserve_raw_bytes_and_complex_chemistry(self) -> None:
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t2-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_adapters"
                _seed_run(conn, rid)
                qys = PORTABLE / "1qys/1qys.cif"
                qys_sha = _sha256_file(qys)

                # 2A. Rosetta@3 native output (`chemistry={"kind":"complex"}`, scoring_protocol, etc.)
                ros_doc = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "ros-v3-cohort",
                    "target_id": "1QYS",
                    "produced_by": {
                        "capability": "rosetta-interface-filter@3",
                        "env_id": "pyrosetta",
                        "randomness": {"seed": None, "pinned": False},
                    },
                    "scoring_protocol": {"scorefxn": "ref2015", "chain_mapping": {"target": "A", "binder": "A"}},
                    "coordinate_provenance": {"source": "input_complex"},
                    "candidates": [{
                        "member_id": "ros_wt",
                        "candidate_id": "ros_wt",
                        "sequence": "DIQMTQSPSS",
                        "length": 10,
                        "chemistry": {"kind": "complex", "length": 92},
                        "scoring_role": "baseline_control",
                        "coordinate_provenance": {"mode": "input"},
                        "eval_role": "unattributed_structure",
                        "structure": {"artifact_ref": "1qys.cif", "format": "mmcif", "sha256": qys_sha},
                        "verdicts": {"overall_verdict": "BASELINE_CONTROL"},
                        "provenance_routes": [{"stage": "interface_scoring", "capability": "rosetta-interface-filter@3"}],
                        "filters": [{"metric": "dG_separated", "value": -24.5, "threshold": -15.0, "passed": True, "why": "ok"}],
                    }],
                    "denominators": {
                        "evaluated": 1, "passed": 1,
                        "filters_applied": 1, "filters_passed": 1, "receptor_mutations": 0,
                    },
                    "limitations": "Authentic Rosetta@3 baseline output.",
                }
                ros_raw_bytes = json.dumps(ros_doc, indent=2).encode("utf-8")
                ros_path = work / "rosetta_cohort.json"
                ros_path.write_bytes(ros_raw_bytes)

                _, refs_ros, rec_ros = _settle_raw_job(
                    conn, assets, run_id=rid, tag="rosetta_v3",
                    capability_id="rosetta-interface-filter", capability_version="3",
                    outputs_files={
                        "1qys.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                        "candidate-cohort.json": (ros_path, "gx_candidate_cohort", "application/json"),
                    },
                )
                self.assertTrue(rec_ros["schema_validation"]["valid"], rec_ros["schema_validation"])
                chk = rec_ros["schema_validation"]["checks"][0]
                self.assertTrue(chk["handoff_adapter"]["validation_view_only"])
                self.assertTrue(chk["handoff_adapter"]["preserves_scientific_topology"])
                self.assertEqual(chk["handoff_adapter"]["preserved_producer_chemistry"], ["complex"])
                # Refinement #3: scientific receipt MUST preserve "complex" rather than rewriting to "linear"
                srep_ros = rec_ros["layer3_coordinate_recomputation"]["structures"][0]
                self.assertEqual(srep_ros["resolved_chemistry"], "complex")
                self.assertFalse(srep_ros["cyclic_required"])
                self.assertEqual(srep_ros["closure"].get("producer_chemistry"), "complex")
                # Raw archived bytes MUST remain bit-for-bit identical to producer output
                archived_meta = assets.describe(refs_ros["candidate-cohort.json"])
                archived_bytes = assets.read_bytes(refs_ros["candidate-cohort.json"], expected_sha256=archived_meta["sha256"])
                self.assertEqual(archived_bytes, ros_raw_bytes)
                self.assertEqual(json.loads(archived_bytes)["candidates"][0]["chemistry"], {"kind": "complex", "length": 92})

                # 2B. AP.Novo@4 native output (`gx.candidate_cohort/1`, dict chemistry linear)
                apnovo_doc = {
                    "schema": "gx.candidate_cohort/1",
                    "cohort_id": "apnovo-v4-cohort",
                    "target_id": "1QYS",
                    "produced_by": {
                        "capability": "apnovo-motif-scaffold@4",
                        "env_id": "apnovo",
                        "randomness": {"seed": 7, "pinned": True},
                    },
                    "conditioning_applied": {"motif": "A1-10"},
                    "rejected": [],
                    "timing": {"seconds": 1.2},
                    "candidates": [{
                        "candidate_id": "ap_001",
                        "sequence": "DIQMTQSPSS",
                        "chemistry": {"kind": "linear", "length": 10},
                        "motif_verification": {"layout_ok": True, "rmsd": 0.8},
                        "structure": {"path": "1qys.cif", "sha256": qys_sha, "motif_path": "motif.cif"},
                        "provenance_routes": [{"stage": "motif_scaffolding", "capability": "apnovo-motif-scaffold@4", "seed": 7}],
                        "filters": [{"metric": "motif_rmsd", "value": 0.8, "threshold": 1.5, "passed": True, "why": "pass"}],
                    }],
                    "denominators": {
                        "generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1,
                        "stage_counts": [], "motif_verification_failed": 0,
                    },
                    "limitations": "Authentic AP.Novo@4 output.",
                }
                ap_view, ap_meta = handoff_adapters.adapt_output_document_for_validation(
                    "apnovo-motif-scaffold@4", "candidate-cohort.json", apnovo_doc
                )
                self.assertIsNotNone(ap_meta)
                self.assertTrue(sci_verification.validate_science_io_document(ap_view)["valid"])
                self.assertEqual(apnovo_doc["candidates"][0]["chemistry"], {"kind": "linear", "length": 10})

                # 2C. RFD4 native output (`rfd4-binder-design@2`, dict chemistry linear, dict stage_counts)
                rfd4_doc = {
                    "schema": "gx.candidate_cohort/1",
                    "cohort_id": "rfd4-cohort",
                    "target_id": "1QYS",
                    "produced_by": {
                        "capability": "rfd4-binder-design@2",
                        "env_id": "gx-rfd4-proteina",
                        "randomness": {"seed": 42, "pinned": True, "note": "fixed"},
                    },
                    "conditioning_applied": {"hotspots": ["A10"]},
                    "timing": {"seconds": 2.0},
                    "candidates": [{
                        "candidate_id": "rfd_001",
                        "chemistry": {"kind": "linear", "length": 10, "sequence": "GGGGGGGGGG"},
                        "structure": {"path": "1qys.cif", "sha256": qys_sha, "upstream_path": "raw.cif", "designed_chain": "B"},
                        "provenance_routes": [{"stage": "backbone_generation", "capability": "rfd4-binder-design@2", "seed": 42}],
                    }],
                    "denominators": {
                        "generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1,
                        "hotspots_requested": 1, "hotspots_conditioned": 1, "hotspots_not_found": 0,
                        "stage_counts": {"requested": 1, "written": 1},
                    },
                    "limitations": "Authentic RFD4 output.",
                }
                rfd_view, rfd_meta = handoff_adapters.adapt_output_document_for_validation(
                    "rfd4-binder-design@2", "candidate-cohort.json", rfd4_doc
                )
                self.assertIsNotNone(rfd_meta)
                self.assertTrue(sci_verification.validate_science_io_document(rfd_view)["valid"])

                # 2D. Negative control: non-allowlisted capability gets ZERO adaptation and fails strict schema
                rogue_doc = dict(rfd4_doc)
                rogue_doc["produced_by"] = {"capability": "unknown-custom-plugin@1", "env_id": "x", "randomness": {"mode": "seeded", "seed": 1}}
                rogue_view, rogue_meta = handoff_adapters.adapt_output_document_for_validation(
                    "unknown-custom-plugin@1", "candidate-cohort.json", rogue_doc
                )
                self.assertIsNone(rogue_meta)
                self.assertFalse(sci_verification.validate_science_io_document(rogue_view)["valid"])
            finally:
                conn.close()

    def test_03_single_member_sha_mismatch_and_mixed_batch_strict_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t3-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_iso"
                _seed_run(conn, rid)
                qys = PORTABLE / "1qys/1qys.cif"
                qys_sha = _sha256_file(qys)
                # Create a second distinct valid linear CIF for candidate B
                qys_b = work / "cand_B.cif"
                qys_b.write_text(qys.read_text(encoding="utf-8") + "\n# distinct_b\n", encoding="utf-8")
                qys_b_sha = _sha256_file(qys_b)
                self.assertNotEqual(qys_sha, qys_b_sha)
                wrong_sha = "f" * 64

                # 3A. Single-member explicit SHA mismatch MUST NEVER fallback-assign!
                coh_single_bad = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "single-bad-sha",
                    "target_id": "1QYS",
                    "produced_by": {"capability": "protein-qc-eval@1", "env_id": "control-plane-python", "randomness": {"mode": "deterministic", "seed": None}},
                    "candidates": [_minimal_v4_candidate("solo_bad", rel_path="1qys.cif", sha256=wrong_sha, chemistry="linear")],
                    "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1, "stage_counts": []},
                    "limitations": "Single-member SHA mismatch test.",
                }
                p_single = work / "coh_single_bad.json"
                p_single.write_text(json.dumps(coh_single_bad), encoding="utf-8")
                _, refs_s, rec_s = _settle_raw_job(
                    conn, assets, run_id=rid, tag="single_bad_sha",
                    capability_id="protein-qc-eval", capability_version="1",
                    outputs_files={
                        "1qys.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                        "candidate-cohort.json": (p_single, "gx_candidate_cohort", "application/json"),
                    },
                )
                self.assertEqual(rec_s["overall_scientific_verdict"], "CONTRADICTED")
                self.assertIsNotNone(rec_s["layer3_coordinate_recomputation"]["structures"][0]["structure_sha_mismatch"])
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as ctx_s:
                    consumption_gate.check_artifact_consumable(
                        conn, rid, refs_s["1qys.cif"],
                        consumer_capability="rosetta-interface-filter@3",
                        consumption_path="direct_artifact_ref",
                    )
                self.assertIn("declared_structure_sha_mismatch", str(ctx_s.exception))

                # 3B. Mixed batch: healthy A + SHA-conflicted B -> A stays ELIGIBLE, ONLY B blocked, physical slice = [A]
                coh_mix_sha = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "mix-sha",
                    "target_id": "1QYS",
                    "produced_by": {"capability": "protein-qc-batch@1", "env_id": "control-plane-python", "randomness": {"mode": "deterministic", "seed": None}},
                    "candidates": [
                        _minimal_v4_candidate("cand_A", rel_path="cand_A.cif", sha256=qys_sha, chemistry="linear"),
                        _minimal_v4_candidate("cand_B", rel_path="cand_B.cif", sha256=wrong_sha, chemistry="linear"),
                    ],
                    "denominators": {"generated": 2, "distinct_entities": 2, "evaluated": 2, "passed": 2, "stage_counts": []},
                    "limitations": "Mixed-batch SHA isolation test.",
                }
                p_mix_sha = work / "coh_mix_sha.json"
                p_mix_sha.write_text(json.dumps(coh_mix_sha), encoding="utf-8")
                _, refs_ms, rec_ms = _settle_raw_job(
                    conn, assets, run_id=rid, tag="mix_sha_iso",
                    capability_id="protein-qc-batch", capability_version="1",
                    outputs_files={
                        "cand_A.cif": (qys, "mmcif_structure", "chemical/x-mmcif"),
                        "cand_B.cif": (qys_b, "mmcif_structure", "chemical/x-mmcif"),
                        "candidate-cohort.json": (p_mix_sha, "gx_candidate_cohort", "application/json"),
                    },
                )
                # Healthy A MUST NOT be tainted!
                self.assertEqual(rec_ms["overall_scientific_verdict"], "VERIFIED")
                gate_ms = consumption_gate.check_artifact_consumable(
                    conn, rid, refs_ms["candidate-cohort.json"],
                    consumer_capability="rosetta-interface-filter@3",
                    consumption_path="named_port",
                )
                self.assertTrue(gate_ms["eligible"])
                self.assertTrue(gate_ms["mixed_cohort_requires_slicing"])
                self.assertEqual(gate_ms["eligible_members"], ["cand_A"])
                self.assertTrue(any(b["member_id"] == "cand_B" for b in gate_ms["blocked_members"]))
                sliced_ms = consumption_gate.materialize_filtered_cohort_if_needed(
                    conn, rid, refs_ms["candidate-cohort.json"], gate_ms
                )
                self.assertNotEqual(sliced_ms, refs_ms["candidate-cohort.json"])
                s_meta = assets.describe(sliced_ms)
                s_doc = json.loads(assets.read_bytes(sliced_ms, expected_sha256=s_meta["sha256"]))
                self.assertEqual([c["member_id"] for c in s_doc["candidates"]], ["cand_A"])
                # Diagnostic read-only keeps A+B intact
                diag_ms = consumption_gate.check_artifact_consumable(
                    conn, rid, refs_ms["candidate-cohort.json"],
                    consumer_capability="audit-inspector@1",
                    consumption_path="direct_artifact_ref",
                    explicit_purpose=consumption_gate.PURPOSE_DIAGNOSTIC,
                )
                self.assertTrue(diag_ms["readonly_diagnostic"])
                orig_meta = assets.describe(refs_ms["candidate-cohort.json"])
                orig_doc = json.loads(assets.read_bytes(refs_ms["candidate-cohort.json"], expected_sha256=orig_meta["sha256"]))
                self.assertEqual([c["member_id"] for c in orig_doc["candidates"]], ["cand_A", "cand_B"])

                # 3C. Mixed batch where rejected/missing member B has NO coordinate file AND NO eligibility row
                #     (and even if an adversarial row tries to pass B via outer cohort file SHA -> MUST NOT pass!)
                coh_missing_b = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "mix-missing-b",
                    "target_id": "1QYS",
                    "produced_by": {"capability": "protein-qc-eval@1", "env_id": "control-plane-python", "randomness": {"mode": "deterministic", "seed": None}},
                    "candidates": [
                        _minimal_v4_candidate("cand_A", rel_path="structures/cand_A.cif", sha256=qys_sha, chemistry="linear"),
                        _minimal_v4_candidate("cand_B_nocoord", rel_path=None, sha256=None, chemistry="linear"),
                    ],
                    "denominators": {"generated": 2, "distinct_entities": 2, "evaluated": 2, "passed": 2, "stage_counts": []},
                    "limitations": "Mixed-batch missing coordinates test.",
                }
                coh_mb_art = assets.publish_bytes(
                    namespace=f"{rid}/jobs/manual", rel_path="candidate-cohort.json",
                    kind="gx_candidate_cohort", data=json.dumps(coh_missing_b).encode("utf-8"),
                    media_type="application/json", provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                )
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_a_only", run_id=rid) as tx:
                    consumption_gate.ensure_tables(tx)
                    # Record ONLY A's verified ELIGIBLE row (B has NO row at all) AND an adversarial
                    # outer-cohort-SHA row for B to prove outer cohort SHA can NEVER pass coordinate-less B!
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id="gxj_manual_mb",
                        capability="protein-qc-eval@1",
                        receipt_artifact_ref=None,
                        receipt_sha256="1" * 64,
                        settlement_event_id=5,
                        published_by_name={"candidate-cohort.json": {"artifact_ref": coh_mb_art.artifact_ref, "sha256": coh_mb_art.sha256}},
                        receipt_doc={
                            "overall_scientific_verdict": "VERIFIED",
                            "consumption_eligibility": [
                                {
                                    "member_id": "cand_A",
                                    "structure_sha256": qys_sha,
                                    "criteria_sha256": "",
                                    "artifact_ref": coh_mb_art.artifact_ref,
                                    "output_name": "structures/cand_A.cif",
                                    "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                    "eligibility_status": "ELIGIBLE",
                                    "reason": "verified_eligible",
                                },
                                {
                                    "member_id": "cand_B_nocoord",
                                    "structure_sha256": coh_mb_art.sha256,
                                    "criteria_sha256": "",
                                    "artifact_ref": coh_mb_art.artifact_ref,
                                    "output_name": "candidate-cohort.json",
                                    "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                    "eligibility_status": "ELIGIBLE",
                                    "reason": "outer_cohort_sha_fallback_attempt",
                                },
                            ],
                        },
                    )
                gate_mb = consumption_gate.check_artifact_consumable(
                    conn, rid, coh_mb_art.artifact_ref,
                    consumer_capability="rosetta-interface-filter@3",
                    consumption_path="named_port",
                )
                self.assertTrue(gate_mb["eligible"])
                self.assertTrue(gate_mb["mixed_cohort_requires_slicing"])
                self.assertEqual(gate_mb["eligible_members"], ["cand_A"])
                self.assertEqual([b["member_id"] for b in gate_mb["blocked_members"]], ["cand_B_nocoord"])
                self.assertIn("missing_structure_coordinates", gate_mb["blocked_members"][0]["reason"])
                sliced_mb = consumption_gate.materialize_filtered_cohort_if_needed(
                    conn, rid, coh_mb_art.artifact_ref, gate_mb
                )
                mb_meta = assets.describe(sliced_mb)
                mb_doc = json.loads(assets.read_bytes(sliced_mb, expected_sha256=mb_meta["sha256"]))
                self.assertEqual([c["member_id"] for c in mb_doc["candidates"]], ["cand_A"])
            finally:
                conn.close()

    def test_04_boltz_v5_cyclization_mechanism_self_consistency_and_criteria_sha(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t4-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_boltz"
                _seed_run(conn, rid)
                ben_cif = PORTABLE / "6ben/6BEN.cif"
                ben_sha = _sha256_file(ben_cif)
                crit_bytes = (PORTABLE / "7zkr/evaluation-criteria.json").read_bytes()
                crit_art = assets.publish_bytes(
                    namespace=f"{rid}/inputs", rel_path="evaluation-criteria.json",
                    kind="gx_evaluation_criteria", data=crit_bytes, media_type="application/json",
                    provenance={}, run_id=rid, actor="test1c1", origin="BACKEND",
                )
                ben_exp_chains = {
                    "A": {
                        "sequence": "RQPQREPQ",
                        "cyclic": True,
                        "cyclic_period": 8,
                        "expected_residues": BEN_TRUE_RESIDUES,
                    }
                }

                def _run_boltz_case(tag: str, chemistry: str, bpv_doc: dict):
                    coh = {
                        "schema": "gx.candidate_cohort/4",
                        "cohort_id": f"boltz-{tag}",
                        "target_id": "6BEN",
                        "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5", "env_id": "boltz", "randomness": {"mode": "seeded", "seed": 1}},
                        "candidates": [_minimal_v4_candidate(f"m_{tag}", rel_path="6BEN.cif", sha256=ben_sha, chemistry=chemistry)],
                        "denominators": {"generated": 1, "distinct_entities": 1, "evaluated": 1, "passed": 1, "stage_counts": []},
                        "limitations": "Boltz@5 self-consistency test.",
                    }
                    p_coh = work / f"coh_{tag}.json"
                    p_bpv = work / f"bpv_{tag}.json"
                    p_coh.write_text(json.dumps(coh), encoding="utf-8")
                    p_bpv.write_text(json.dumps(bpv_doc), encoding="utf-8")
                    return _settle_raw_job(
                        conn, assets, run_id=rid, tag=tag,
                        capability_id="macrocycle-boltz2-cofold-eval", capability_version="5",
                        outputs_files={
                            "6BEN.cif": (ben_cif, "predicted_structure", "chemical/x-mmcif"),
                            "candidate-cohort.json": (p_coh, "gx_candidate_cohort", "application/json"),
                            "boltz-parse-verification.json": (p_bpv, "json_report", "application/json"),
                        },
                        input_pins=[{"role": "evaluation_criteria", "artifact_ref": crit_art.artifact_ref, "sha256": crit_art.sha256}],
                    )

                # 4A (Refinement #1 Positive): head_to_tail_amide with cyclic_period=8 matching length & parsed_bonds=[]
                #     MUST be ALLOWED and MUST persist real `criteria_sha256` into eligibility log!
                jid_ht, refs_ht, rec_ht = _run_boltz_case("ht_empty_bonds_ok", "head_to_tail_amide", {
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "expected_chains": ben_exp_chains,
                    "parsed_chains": [{"name": "A", "entity_id": 0, "cyclic_period": 8, "residues": BEN_TRUE_RESIDUES}],
                    "expected_bonds": [{"kind": "head_to_tail_amide", "atom1": ["A", 8, "C"], "atom2": ["A", 1, "N"]}],
                    "parsed_bonds": [],
                    "issues": [],
                })
                self.assertEqual(rec_ht["overall_scientific_verdict"], "VERIFIED", rec_ht)
                elig_log = conn.execute(
                    "SELECT criteria_sha256, eligibility_status FROM p0_consumption_eligibility_log WHERE job_id=? AND downstream_purpose=?",
                    (jid_ht, consumption_gate.PURPOSE_GENERAL),
                ).fetchone()
                self.assertEqual(elig_log["eligibility_status"], "ELIGIBLE")
                self.assertEqual(elig_log["criteria_sha256"], crit_art.sha256)
                v_ht = consumption_gate.check_artifact_consumable(
                    conn, rid, refs_ht["6BEN.cif"],
                    consumer_capability="eval-macrocycle-interface-developability@3",
                    consumption_path="direct_artifact_ref",
                    criteria_sha256=crit_art.sha256,
                )
                self.assertTrue(v_ht["eligible"])

                # 4B (Refinement #1 Negative): head_to_tail_amide with cyclic_period=0 & parsed_bonds=[] -> BLOCKED!
                _, refs_cp0, rec_cp0 = _run_boltz_case("ht_cp0_fail", "head_to_tail_amide", {
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "expected_chains": {},
                    "parsed_chains": [{"name": "A", "entity_id": 0, "cyclic_period": 0, "residues": BEN_TRUE_RESIDUES}],
                    "expected_bonds": [],
                    "parsed_bonds": [],
                    "issues": [],
                })
                self.assertEqual(rec_cp0["overall_scientific_verdict"], "CONTRADICTED")
                self.assertIn("boltz_cyclic_bonds_empty", rec_cp0["layer3_coordinate_recomputation"]["structures"][0]["boltz_self_consistency_issues"])
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, refs_cp0["6BEN.cif"],
                        consumer_capability="eval-macrocycle-interface-developability@3",
                        consumption_path="direct_artifact_ref",
                    )

                # 4C (Refinement #1 Negative): non-head-to-tail (`sidechain_lactam`) with parsed_bonds=[] -> BLOCKED!
                _, refs_lac, rec_lac = _run_boltz_case("lactam_empty_bonds_fail", "sidechain_lactam", {
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "expected_chains": {},
                    "parsed_chains": [{"name": "A", "entity_id": 0, "cyclic_period": 8, "residues": BEN_TRUE_RESIDUES}],
                    "expected_bonds": [{"kind": "sidechain_lactam", "atom1": ["A", 6, "CD"], "atom2": ["A", 1, "N"]}],
                    "parsed_bonds": [],
                    "issues": [],
                })
                self.assertEqual(rec_lac["overall_scientific_verdict"], "CONTRADICTED")
                self.assertIn("boltz_cyclic_bonds_empty", rec_lac["layer3_coordinate_recomputation"]["structures"][0]["boltz_self_consistency_issues"])

                # 4D (Negative): parse_graph_confirmed=True with empty parsed_chains=[] -> BLOCKED!
                _, _, rec_empty = _run_boltz_case("empty_chains_fail", "head_to_tail_amide", {
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "parsed_chains": [],
                    "parsed_bonds": [],
                    "issues": [],
                })
                self.assertEqual(rec_empty["overall_scientific_verdict"], "CONTRADICTED")
                self.assertIn("boltz_parsed_chains_empty", rec_empty["layer3_coordinate_recomputation"]["structures"][0]["boltz_self_consistency_issues"])

                # 4E (Negative): parse_graph_confirmed=True with residue conflict (LYS/DLE vs 6BEN DAR/GLN) -> BLOCKED!
                _, _, rec_res = _run_boltz_case("residue_conflict_fail", "head_to_tail_amide", {
                    "schema": "gx.boltz_parse_verification/1",
                    "parser_pin_matched": True,
                    "same_sequence_entity_collision": False,
                    "parse_graph_confirmed": True,
                    "parsed_chains": [{"name": "A", "entity_id": 0, "cyclic_period": 8, "residues": ["LYS", "DLE", "LYS", "DLE", "LYS", "DLE", "LYS", "DLE"]}],
                    "parsed_bonds": [[["A", 8, "DLE", "C"], ["A", 1, "LYS", "N"]]],
                    "issues": [],
                })
                self.assertEqual(rec_res["overall_scientific_verdict"], "CONTRADICTED")
                issues_res = rec_res["layer3_coordinate_recomputation"]["structures"][0]["boltz_self_consistency_issues"]
                self.assertTrue(any("boltz_receipt_coordinate_residue_conflict" in x for x in issues_res), issues_res)
            finally:
                conn.close()

    def test_05_explicit_through_event_and_criteria_sha_never_fallback_to_legacy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t5-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_cut"
                _seed_run(conn, rid)
                qys = PORTABLE / "1qys/1qys.cif"
                art = assets.publish_bytes(
                    namespace=f"{rid}/jobs/j1", rel_path="1qys.cif",
                    kind="mmcif_structure", data=qys.read_bytes(), media_type="chemical/x-mmcif",
                    provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                )
                crit_a = "a" * 64
                crit_b = "b" * 64
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_elig", run_id=rid) as tx:
                    consumption_gate.ensure_tables(tx)
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id="gxj_cut",
                        capability="protein-qc-eval@1",
                        receipt_artifact_ref=None,
                        receipt_sha256="9" * 64,
                        settlement_event_id=50,
                        published_by_name={"1qys.cif": {"artifact_ref": art.artifact_ref, "sha256": art.sha256}},
                        receipt_doc={
                            "overall_scientific_verdict": "VERIFIED",
                            "consumption_eligibility": [{
                                "member_id": "m1",
                                "structure_sha256": art.sha256,
                                "criteria_sha256": crit_a,
                                "artifact_ref": art.artifact_ref,
                                "output_name": "1qys.cif",
                                "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                "eligibility_status": "ELIGIBLE",
                                "reason": "verified_eligible",
                            }],
                        },
                    )
                # Explicit through_event BEFORE 50 MUST NOT fall back to legacy `p0_consumption_eligibility`
                self.assertEqual(
                    consumption_gate._query_eligibility_rows(
                        conn, rid, artifact_ref=art.artifact_ref, through_event=10
                    ),
                    [],
                )
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art.artifact_ref,
                        consumer_capability="rosetta-interface-filter@3",
                        consumption_path="direct_artifact_ref",
                        through_event=10,
                    )
                # Explicit criteria_sha256 mismatch MUST NOT fall back to crit_a or legacy table
                self.assertEqual(
                    consumption_gate._query_eligibility_rows(
                        conn, rid, artifact_ref=art.artifact_ref, criteria_sha256=crit_b
                    ),
                    [],
                )
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, art.artifact_ref,
                        consumer_capability="rosetta-interface-filter@3",
                        consumption_path="direct_artifact_ref",
                        criteria_sha256=crit_b,
                    )
                # Exact match passes
                ok = consumption_gate.check_artifact_consumable(
                    conn, rid, art.artifact_ref,
                    consumer_capability="rosetta-interface-filter@3",
                    consumption_path="direct_artifact_ref",
                    through_event=50,
                    criteria_sha256=crit_a,
                )
                self.assertTrue(ok["eligible"])
            finally:
                conn.close()

    def test_06_ec3_missing_sha_or_borrowed_conformer_downgraded_to_unassessed(self) -> None:
        def _build_ec3_run(tag: str, *, include_criteria_sha: bool, include_struct_sha: bool, borrow_other_sha: bool, passed: bool) -> dict:
            with tempfile.TemporaryDirectory(prefix=f"gx-1c1-ec3-{tag}-") as td:
                work = Path(td)
                conn, assets = _open_temp_db(work)
                try:
                    rid = f"gxr_ec3_{tag}"
                    _seed_run(conn, rid, flags={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
                    crit_doc = json.loads((PORTABLE / "7zkr/evaluation-criteria.json").read_text())
                    # This fixture commissions a direct comparison and individual poses for this target.
                    crit_doc["target_spec_sha256"] = "3" * 64
                    crit_doc["dimensions"]["inter_model_consensus"] = {"required": True, "min_independent_families": 2,
                                                                      "max_inter_model_rmsd_angstrom": 2.0}
                    for dimension in ("site_contact", "geometry"):
                        crit_doc["dimensions"][dimension]["required"] = False
                    crit_bytes = json.dumps(crit_doc).encode("utf-8")
                    crit_art = assets.publish_bytes(
                        namespace=f"{rid}/inputs", rel_path="evaluation-criteria.json",
                        kind="gx_evaluation_criteria", data=crit_bytes, media_type="application/json",
                        provenance={}, run_id=rid, actor="test1c1", origin="BACKEND",
                    )
                    sha_af2 = "1" * 64
                    sha_ptx = "2" * 64
                    sha_borrowed = "9" * 64
                    ts_sha = "3" * 64
                    now = clock.now_iso()
                    for jid, cap_id, cap_ver, fam_cap, c_sha in (
                        ("gxj_ec3_af2", "af2-macrocycle-cofold-eval", "1", "af2-macrocycle-cofold-eval@1", sha_af2),
                        ("gxj_ec3_ptx", "protenix-20250630-macrocycle-cofold-eval", "2", "protenix-20250630-macrocycle-cofold-eval@2", sha_ptx),
                    ):
                        coh_ev = {
                            "schema": "gx.candidate_cohort/4",
                            "produced_by": {"capability": fam_cap},
                            "candidates": [{
                                "candidate_id": "GGGGGGGG",
                                "canonical_entity_key": "head_to_tail_amide:GGGGGGGG",
                                "sequence": "GGGGGGGG",
                                "structure": {"artifact_ref": "pred.cif", "format": "mmcif", "sha256": c_sha},
                                "evaluation_lineage": {
                                    "target_spec_sha256": ts_sha,
                                    "evaluation_criteria_sha256": crit_art.sha256,
                                    "conformer_structure_sha256": c_sha,
                                },
                                "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.1},
                                "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                            }],
                        }
                        ev_art = assets.publish_bytes(
                            namespace=f"{rid}/jobs/{jid}", rel_path="candidate-cohort.json",
                            kind="gx_candidate_cohort", data=json.dumps(coh_ev).encode("utf-8"),
                            media_type="application/json", provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                        )
                        with store.transaction(conn, transaction_owner="Test1C1", operation="seed_refold", run_id=rid) as tx:
                            tx.execute(
                                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
                                "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                                "preflight_json, side_effect_status, timeout_seconds, staging_ref, created_at) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (jid, rid, cap_id, cap_ver, "control-plane-python", "SUCCEEDED",
                                 f"ik_{jid}_{tag}", "{}", "LOCAL_SUBPROCESS", crit_art.artifact_ref,
                                 "{}", "{}", "APPLIED", 60, f"staging/{jid}", now),
                            )
                            tx.execute("UPDATE artifacts SET job_id=? WHERE artifact_ref=?", (jid, ev_art.artifact_ref))

                    p_eng: dict = {
                        "capability": "af2-macrocycle-cofold-eval@1",
                        "architecture_family": "af2_cyclic",
                    }
                    s_eng: dict = {
                        "capability": "protenix-20250630-macrocycle-cofold-eval@2",
                        "architecture_family": "protenix",
                    }
                    if include_struct_sha:
                        p_eng["structure_sha256"] = sha_af2
                        s_eng["structure_sha256"] = sha_borrowed if borrow_other_sha else sha_ptx
                    if include_criteria_sha:
                        p_eng["evaluation_criteria_sha256"] = crit_art.sha256
                        s_eng["evaluation_criteria_sha256"] = crit_art.sha256

                    mol_entry: dict = {
                        "canonical_entity_key": "head_to_tail_amide:GGGGGGGG",
                        "sequence": "GGGGGGGG",
                        "target_spec_sha256": ts_sha,
                        "direct_inter_model_ligand_rmsd_angstrom": 1.1 if passed else 8.5,
                        "inter_model_rmsd_threshold_angstrom": 2.0,
                        "inter_model_rmsd_status": "MET" if passed else "UNMET",
                        "consensus_disposition": "CONSENSUS_PROMOTABLE" if passed else "CONSENSUS_REJECTED",
                        "primary_engine": p_eng,
                        "secondary_engine": s_eng,
                    }
                    ec3_doc: dict = {
                        "schema": "gx.eval_card_consensus/3",
                        "target_spec_sha256": ts_sha,
                        "molecules": [mol_entry],
                    }
                    if include_criteria_sha:
                        ec3_doc["evaluation_criteria_sha256"] = crit_art.sha256
                        mol_entry["evaluation_criteria_sha256"] = crit_art.sha256
                    ec3_art = assets.publish_bytes(
                        namespace=f"{rid}/jobs/j_ec3", rel_path="consensus-verdict.json",
                        kind="json_report", data=json.dumps(ec3_doc).encode("utf-8"),
                        media_type="application/json", provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                    )
                    with store.transaction(conn, transaction_owner="Test1C1", operation="seed_ec3", run_id=rid) as tx:
                        tx.execute(
                            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
                            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                            "preflight_json, side_effect_status, timeout_seconds, staging_ref, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ("gxj_ec3", rid, "eval-macrocycle-orthogonal-consensus", "3",
                             "control-plane-python", "SUCCEEDED", f"ik_ec3_{tag}", "{}",
                             "LOCAL_SUBPROCESS", crit_art.artifact_ref, "{}", "{}", "APPLIED", 60, "staging/ec3", now),
                        )
                        tx.execute(
                            "UPDATE artifacts SET job_id=? WHERE artifact_ref=?",
                            ("gxj_ec3", ec3_art.artifact_ref),
                        )
                    return evidence_audit_closeout.build_evidence_table(conn, rid)
                finally:
                    conn.close()

        # Missing criteria_sha256 -> UNASSESSED, 0 promotable
        et_no_crit = _build_ec3_run("no_crit", include_criteria_sha=False, include_struct_sha=True, borrow_other_sha=False, passed=True)
        self.assertEqual(et_no_crit["summary_facts"]["promotable_candidates"], [])
        self.assertEqual(et_no_crit["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")

        # Missing structure_sha256 -> UNASSESSED, 0 promotable
        et_no_sha = _build_ec3_run("no_sha", include_criteria_sha=True, include_struct_sha=False, borrow_other_sha=False, passed=True)
        self.assertEqual(et_no_sha["summary_facts"]["promotable_candidates"], [])
        self.assertEqual(et_no_sha["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")

        # Borrowed different conformer SHA -> UNASSESSED, 0 promotable
        et_borrow = _build_ec3_run("borrow", include_criteria_sha=True, include_struct_sha=True, borrow_other_sha=True, passed=True)
        self.assertEqual(et_borrow["summary_facts"]["promotable_candidates"], [])
        self.assertEqual(et_borrow["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")

        # Positive control: complete matching criteria_sha256 + matching conformer SHAs on both sides -> PROMOTABLE!
        et_valid = _build_ec3_run("valid", include_criteria_sha=True, include_struct_sha=True, borrow_other_sha=False, passed=True)
        self.assertEqual(et_valid["summary_facts"]["promotable_candidates"], ["GGGGGGGG"])
        self.assertEqual(et_valid["molecule_adjudications"][0]["molecule_verdict"], "PROMOTABLE")

        # An adverse source value without the participating structures or frozen lock remains visible.
        et_refute = _build_ec3_run("refute", include_criteria_sha=False, include_struct_sha=False, borrow_other_sha=False, passed=False)
        self.assertEqual(et_refute["summary_facts"]["promotable_candidates"], [])
        self.assertEqual(et_refute["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")
        recorded, = [r for r in et_refute["rows"] if r["metric_id"] == "direct_inter_model_ligand_rmsd_angstrom" and r["source_artifact_ref"]]
        self.assertEqual((recorded["value"], recorded["status"], recorded["affects_promotion"]), (8.5, "UNMET", False))
        self.assertIn("missing_criteria_sha256", recorded["adjudication_exclusion"])

    def test_07_cross_run_rsi_member_artifact_granularity_in_shadow_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t7-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_rsi"
                _seed_run(conn, rid, flags={upgrade_flags.FLAG_CROSS_RUN_RSI: True, "rsi_mode": "shadow"})
                self.assertEqual(upgrade_flags.rsi_rollout_policy(conn, rid)["mode"], "shadow")
                qys = PORTABLE / "1qys/1qys.cif"
                art_a = assets.publish_bytes(
                    namespace=f"{rid}/jobs/j_mix", rel_path="cand_A.cif",
                    kind="mmcif_structure", data=qys.read_bytes(), media_type="chemical/x-mmcif",
                    provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                )
                art_b = assets.publish_bytes(
                    namespace=f"{rid}/jobs/j_mix", rel_path="cand_B.cif",
                    kind="mmcif_structure", data=qys.read_bytes() + b"\n# bad\n", media_type="chemical/x-mmcif",
                    provenance={}, run_id=rid, actor="test1c1", origin="JOB_OUTPUT",
                )
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_rsi_elig", run_id=rid) as tx:
                    consumption_gate.ensure_tables(tx)
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id="gxj_shared_mix",
                        capability="protein-qc-eval@1",
                        receipt_artifact_ref=None,
                        receipt_sha256="7" * 64,
                        settlement_event_id=10,
                        published_by_name={
                            "cand_A.cif": {"artifact_ref": art_a.artifact_ref, "sha256": art_a.sha256},
                            "cand_B.cif": {"artifact_ref": art_b.artifact_ref, "sha256": art_b.sha256},
                        },
                        receipt_doc={
                            "overall_scientific_verdict": "VERIFIED",
                            "consumption_eligibility": [
                                {
                                    "member_id": "cand_A",
                                    "structure_sha256": art_a.sha256,
                                    "criteria_sha256": "",
                                    "artifact_ref": art_a.artifact_ref,
                                    "output_name": "cand_A.cif",
                                    "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                    "eligibility_status": "ELIGIBLE",
                                    "reason": "verified_eligible",
                                },
                                {
                                    "member_id": "cand_B",
                                    "structure_sha256": art_b.sha256,
                                    "criteria_sha256": "",
                                    "artifact_ref": art_b.artifact_ref,
                                    "output_name": "cand_B.cif",
                                    "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                                    "eligibility_status": "INELIGIBLE_CONTRADICTED",
                                    "reason": "declared_structure_sha_mismatch",
                                },
                            ],
                        },
                    )
                acc_a = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                    conn, rid, capability="protein-qc-eval@1", job_id="gxj_shared_mix",
                    result_ref=art_a.artifact_ref, member_id="cand_A", structure_sha256=art_a.sha256,
                )
                acc_b = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                    conn, rid, capability="protein-qc-eval@1", job_id="gxj_shared_mix",
                    result_ref=art_b.artifact_ref, member_id="cand_B", structure_sha256=art_b.sha256,
                )
                self.assertEqual(acc_a["status"], "ACCEPTED", acc_a)
                self.assertTrue(acc_a["accepted"])
                self.assertEqual(acc_b["status"], "CONTRADICTED", acc_b)
                self.assertFalse(acc_b["accepted"])
            finally:
                conn.close()

    def test_08_version_routing_isolates_active_trial_and_preserves_historical_replay(self) -> None:
        scope_info = {
            "enabled": {"macrocycle-stage1-filter@4", "macrocycle-stage1-filter@5", "macrocycle-stage1-filter@7"},
            "selectable": set(),
            "disabled": set(),
            "is_banned": lambda _: False,
        }
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t8-") as td:
            work = Path(td)
            conn, _ = _open_temp_db(work)
            try:
                # 8A. Active new run: Node 1 explicitly pins quarantined @5; sibling Node 2 bare request MUST resolve to @7!
                rid_active = "gxr_active_trial"
                _seed_run(conn, rid_active, flags={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True}, historical_replay=False, status="ACTIVE")
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_v5_node", run_id=rid_active) as tx:
                    tx.execute(
                        "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("dec_0", rid_active, f"{rid_active}/test", "dec_0.json", "research_decision", "0" * 64, 2, 1, clock.now_iso()),
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (rid_active, 1, "Active study", "OPEN", "{}", "[]", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) VALUES(?,?,?,?,?,?)",
                        (rid_active, 1, "1" * 64, None, "{}", "dec_0"),
                    )
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("br_1", rid_active, "dec_0", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("node_trial_v5", rid_active, "br_1", 1, "dec_0",
                         json.dumps({"op": "add_node", "capability": "macrocycle-stage1-filter@5"}), "op_trial_v5"),
                    )
                res_pin, _, _, rec_pin = version_routing.resolve_with_receipt(
                    "macrocycle-stage1-filter@5", scope_info, conn=conn, run_id=rid_active,
                    flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
                )
                self.assertEqual(res_pin, "macrocycle-stage1-filter@5")
                self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

                res_sib, _, _, rec_sib = version_routing.resolve_with_receipt(
                    "macrocycle-stage1-filter", scope_info, conn=conn, run_id=rid_active,
                    flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
                )
                self.assertEqual(res_sib, "macrocycle-stage1-filter@7")
                self.assertEqual(rec_sib["resolution_source"], "verified_default_route")

                # 8B. Historical replay run with prior @4 node MUST preserve @4 (`historical_replay_pin`)!
                rid_hist = "gxr_hist_replay"
                _seed_run(conn, rid_hist, flags={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True}, historical_replay=True, status="ACTIVE")
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_v4_hist", run_id=rid_hist) as tx:
                    tx.execute(
                        "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("dec_h0", rid_hist, f"{rid_hist}/test", "dec_h0.json", "research_decision", "0" * 64, 2, 1, clock.now_iso()),
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (rid_hist, 1, "Historical replay", "OPEN", "{}", "[]", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) VALUES(?,?,?,?,?,?)",
                        (rid_hist, 1, "2" * 64, None, "{}", "dec_h0"),
                    )
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("br_h", rid_hist, "dec_h0", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("node_hist_v4", rid_hist, "br_h", 1, "dec_h0",
                         json.dumps({"op": "add_node", "capability": "macrocycle-stage1-filter@4"}), "op_hist_v4"),
                    )
                res_hist, _, _, rec_hist = version_routing.resolve_with_receipt(
                    "macrocycle-stage1-filter", scope_info, conn=conn, run_id=rid_hist,
                    flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
                )
                self.assertEqual(res_hist, "macrocycle-stage1-filter@4")
                self.assertEqual(rec_hist["resolution_source"], "historical_replay_pin")
            finally:
                conn.close()

    def test_09_non_molecular_report_native_preservation_and_playbook_210(self) -> None:
        # 9A. Non-molecular literature survey preserves native summary without molecular-promotion boilerplate
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t9-") as td:
            work = Path(td)
            conn, _ = _open_temp_db(work)
            try:
                rid = "gxr_lit_survey"
                _seed_run(conn, rid, flags={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
                ev = evidence_audit_closeout.build_evidence_table(conn, rid)
                self.assertFalse(ev["summary_facts"]["has_molecular_promotion_criteria"])
                self.assertEqual(ev["rows"], [])
                self.assertEqual(ev["ec4_independence"]["status"], "NOT_APPLICABLE")
                native_reason = "调研汇总了 12 篇关于耐热海藻糖酶结构机制的近年文献，识别出 3 条保守活性位点特征。"
                native_rat = "所有引用均来自 PubMed / EuropePMC 原始摘要与全文记录。"
                gp = evidence_audit_closeout.enforce_evidence_grounded_presentation(
                    draft_title=None,
                    draft_summary=native_reason,
                    draft_rationale=native_rat,
                    evidence_table=ev,
                    zh=True,
                )
                self.assertTrue(gp.get("non_molecular_native_preserved"))
                self.assertIn(native_reason, gp["summary"])
                self.assertNotIn("无候选满足跨模型晋级判据", gp["summary"])
                self.assertNotIn("无候选满足跨模型晋级判据", gp["title"])
                md = research_page.page({
                    "goal": "调研耐热海藻糖酶文献进展",
                    "final_decision": {"decision_ref": "dec_1", "rendered": {"reason": native_reason, "rationale": native_rat, "unresolved": []}, "evidence_refs": []},
                    "closure": {"committed_event": 5, "closed_event": 5},
                    "jobs": [],
                    "materials": [],
                    "predictions": [],
                    "post_read_actions": [],
                    "readings": [],
                    "rejected_decisions": [],
                    "grounded_presentation": gp,
                    "evidence_table": ev,
                })
                self.assertIn(native_reason, md)
                self.assertNotIn("无候选满足跨模型晋级判据", md)
            finally:
                conn.close()

        # 9B. Playbook 2.1.0 loaded, routed, higher weight than 2.0.0, free of stale @2/@5/@1
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, (), f"Unavailable plugins: {snap.unavailable}")
        skills = {s["reference"]: s for s in snap.skills}
        self.assertIn("macrocycle-design-playbook@2.0.0", skills)
        self.assertIn("macrocycle-design-playbook@2.1.0", skills)
        self.assertGreater(
            skills["macrocycle-design-playbook@2.1.0"]["selection_weight"],
            skills["macrocycle-design-playbook@2.0.0"]["selection_weight"],
        )
        pb21_dir = GX_H / "plugins/installed/org.gx.knowledge.macrocycle-design-playbook/2.1.0"
        pb21_text = (pb21_dir / "source.txt").read_text(encoding="utf-8") + "\n" + (pb21_dir / "skill.json").read_text(encoding="utf-8")
        for stale in (
            "mpnn-sequence-design@2",
            "eval-macrocycle-interface-developability@1",
            "eval-protein-binder-standard@1",
        ):
            self.assertNotIn(stale, pb21_text)
        for fresh in (
            "mpnn-sequence-design@3",
            "macrocycle-stage1-filter@7",
            "eval-macrocycle-orthogonal-consensus@3",
            "eval-macrocycle-interface-developability@3",
            "eval-protein-binder-standard@3",
        ):
            self.assertIn(fresh, pb21_text)
        vr_cfg = version_routing.routing_config().get("families", {}).get("macrocycle-design-playbook", {})
        self.assertEqual(vr_cfg.get("verified_default_version"), "macrocycle-design-playbook@2.2.0")
        self.assertIn("macrocycle-design-playbook@2.1.0", vr_cfg.get("verified_fallback_versions", []))
        self.assertTrue(vr_cfg.get("compatibility_confirmed"))

    def test_10_failed_job_with_empty_staging_settles_cleanly_without_none_recovery_crash(self) -> None:
        """A non-zero exit job that writes 0 output files MUST settle cleanly as FAILED (returning stderr
        so Lead can self-recover) instead of crashing `JobService._settle` with AttributeError on None recovery."""
        with tempfile.TemporaryDirectory(prefix="gx-1c1-t10-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_1c1_fail_empty"
                _seed_run(conn, rid)
                out_contract = [{"name": "polymer-records.json", "kind": "json_report", "media_type": "application/json", "required": True}]
                manifest_sha = _register_raw_capability(
                    conn, capability_id="fail-empty-qc", capability_version="1", outputs_contract=out_contract
                )
                jid = "gxj_1c1_fail_empty"
                store_root = Path(os.path.realpath(storage.store_dir(conn)))
                staging_rel = f"artifacts/.staging/jobs/{jid}/stg_empty01"
                (store_root / staging_rel).mkdir(parents=True, exist_ok=True)
                now = clock.now_iso()
                in_art = assets.publish_bytes(
                    namespace=f"{rid}/jobs/{jid}", rel_path="input_manifest.json",
                    kind="input_manifest", data=b"{}", media_type="application/json",
                    provenance={}, run_id=rid, actor="test1c1", origin="INGEST",
                )
                submit_intent = {
                    "capability_id": "fail-empty-qc",
                    "capability_version": "fail-empty-qc@1",
                    "manifest_sha256": manifest_sha,
                    "outputs": out_contract,
                }
                with store.transaction(conn, transaction_owner="Test1C1", operation="seed_fail_job", run_id=rid) as tx:
                    tx.execute(
                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
                        "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                        "preflight_json, side_effect_status, timeout_seconds, staging_ref, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            jid, rid, "fail-empty-qc", "1", "control-plane-python", "RUNNING",
                            f"ik_{jid}", json.dumps(submit_intent), "LOCAL_SUBPROCESS", in_art.artifact_ref,
                            "{}", "{}", "APPLIED", 60, staging_rel, now,
                        ),
                    )
                js = JobService(conn, actor="test1c1")
                jpaths = js._paths(jid)
                jpaths.stderr.parent.mkdir(parents=True, exist_ok=True)
                jpaths.stderr.write_text("ValueError: Atom disagrees with deposited label position ('A', 20)\n", encoding="utf-8")
                jpaths.stdout.write_text("", encoding="utf-8")
                row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
                js._settle(row, {
                    "result": runner_mod.RESULT_EXITED,
                    "started": True,
                    "exit_code": 1,
                    "wall_seconds": 0.2,
                    "files": [],
                })
                final_row = conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()
                self.assertEqual(final_row["status"], "FAILED")
                stderr_art = conn.execute(
                    "SELECT artifact_ref, sha256 FROM artifacts WHERE job_id=? AND kind='job_stderr'",
                    (jid,),
                ).fetchone()
                self.assertIsNotNone(stderr_art)
                stderr_txt = assets.read_bytes(stderr_art["artifact_ref"], expected_sha256=stderr_art["sha256"]).decode("utf-8")
                self.assertIn("Atom disagrees with deposited label position", stderr_txt)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
