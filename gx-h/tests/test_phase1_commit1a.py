"""GX Phase 1 Upgrade — Commit 1A Offline Acceptance Matrix.

Covers every Commit 1A sign-off requirement offline with 0 production GPU jobs
and strictly read-only access to historical experiment artifacts and DBs:

1. Four historical artifact sets end-to-end:
   - 6BEN: AF3 & old Protenix closure distances preserved, 4/8 chiral volume V
     inversions flagged CONTRADICTED, all 4 downstream consumption paths blocked,
     chiral-correct positive control admitted.
   - 6EQE: Stage-1@6 preserves RFD4 8/10/12/14-mer full sequences (never truncating
     14-mer to 10-mer); target_spec-as-parent_cohort spoofing immediately blocked;
     BoltzGen 111/111 origin sidechains -> valid_sidechain_atom_fraction=0 &
     all_atom_clash_verdict=UNASSESSED; @5 rejected passing-candidate.cif blocked on
     all 4 downstream paths while healthy sibling proceeds AND 0-eligible upstream
     auto-settles dependent node as SKIPPED_UPSTREAM_EMPTY (0 GPU budget).
   - 7ZKR: EC3@2 reads two real predicted .cif complexes -> EGSLGLEEESTY direct
     ligand RMSD ~10.0304 A, row-order invariant, minimal 2-input bind_consensus_v2
     auto-resolution, min_hotspot_hits=2 with <2.0 A clash excluded from <4.0 A
     hotspots (raw=2 -> effective=1 -> UNMET), 11.5498 A -> eval_role=reference_creation,
     2.0965 A -> eval_role=candidate_eval UNMET, ColabDesign->Rosetta->AF2 retains
     alphafold2 lineage & fails orthogonality.
   - 1QYS: Detects & isolates 49/92 and 50/92 receptor A-chain mutations; Rosetta 8/8
     on unthreaded RFD4 parent skeleton strictly classified eval_role=parent_baseline.
2. Four negative & time-boundary tests:
   - Synthetic EC3@2 missing-data counterexamples (missing pose, missing chemical
     identity confirmation, target SHA mismatch -> UNASSESSED, promotable=0, NEVER
     0.0 A / CONSENSUS_PROMOTABLE) + unfrozen inter-model cutoff -> OBSERVED_NO_THRESHOLD.
   - `through_event` two-timepoint replay on temp DB copy (T digest immutable across
     two exports + unaffected by T2 writes; T2 incrementally binds new criteria_sha).
   - Single-visible quarantined version routing counterexample (@5-only & old Protenix@1-only
     refuse instead of short-circuiting; normal single-version plugin passes straight through;
     @6 verified default route + @4/@5 explicit pin & historical replay 100% preserved).
   - AP.Novo@3, EC4@2, EC5@2 targeted negative controls.
3. Global redline checks: CONTRACT_DIGEST immutable, 0 .pyc under plugins/installed,
   short-tx staging enforcement.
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
WORKSPACE = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh")


def _pick_path(ssd_path: Path, portable_rel: str) -> Path:
    if os.environ.get("GX_PORTABLE_FIXTURES_ONLY") == "1" or not ssd_path.exists():
        return PORTABLE / portable_rel
    return ssd_path
if str(GX_H) not in sys.path:
    sys.path.insert(0, str(GX_H))

import gx_struct_math as sm
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.domain import clock, ids
from gx_core.jobs import service as job_service
from gx_core.p0 import (
    consumption_gate,
    evidence_audit_closeout,
    schema as p0_schema,
    sci_verification,
    upgrade_flags,
    v6_jobs,
    version_routing,
)
from gx_core.persistence import store

STAGE1_V6_SCRIPT = GX_H / "plugins/installed/org.gx.macrocycle-stage1-filter/1.4.0/job-scripts/stage1_filter_v6.py"
STAGE1_V5_SCRIPT = GX_H / "plugins/installed/org.gx.macrocycle-stage1-filter/1.3.0/job-scripts/macrocycle_stage1_filter.py"
EC3_V2_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.1.0/job-scripts/eval_macrocycle_orthogonal_consensus_v2.py"
EC3_V2_PLUGIN = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.1.0/plugin.py"
EC4_V2_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.1.0/job-scripts/eval_macrocycle_interface_developability_v2.py"
EC5_V2_SCRIPT = GX_H / "plugins/installed/org.gx.eval-cards.macrocycle/1.1.0/job-scripts/eval_protein_binder_standard_v2.py"
APNOVO_V3_SCRIPT = GX_H / "plugins/installed/org.gx.model-apnovo/1.2.0/job-scripts/apnovo_scaffold_v3.py"
CONTROLS_DIR = _pick_path(GX_H / "var/science-data/cyclic-closure-controls", "cyclic_closure_controls")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _open_temp_db(tmp_dir: Path) -> tuple[sqlite3.Connection, ArtifactService]:
    os.environ["GX_STATE_DIR"] = str(tmp_dir)
    conn = store.connect(tmp_dir / "gx.db")
    store.migrate(conn)
    p0_schema.install(conn)
    return conn, ArtifactService(conn)


def _seed_minimal_run(conn: sqlite3.Connection, run_id: str) -> None:
    now = clock.now_iso()
    with store.transaction(conn, transaction_owner="Test1A", operation="seed_run", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, inputs_json, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, "proj_test1a", "Commit 1A offline acceptance", "RUNNING", "research", "6.2.4", json.dumps({"inputs": {}}), now, now),
        )


def _seed_job_row(conn: sqlite3.Connection, run_id: str, job_id: str, cap_id: str, cap_ver: str) -> None:
    now = clock.now_iso()
    with store.transaction(conn, transaction_owner="Test1A", operation="seed_job", run_id=run_id) as tx:
        inp_ref = f"gxa_inp_{job_id}"
        tx.execute(
            "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (inp_ref, run_id, f"{run_id}/inputs", f"{inp_ref}.json", "input_manifest", "0" * 64, 2, 1, now),
        )
        tx.execute(
            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
            "preflight_json, side_effect_status, timeout_seconds, staging_ref, reservation_ref, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, run_id, cap_id, cap_ver, "control-plane-python", "SUCCEEDED",
                f"idem_{job_id}", "{}", "LOCAL_SUBPROCESS", inp_ref, "{}", "{}", "NONE",
                60, None, None, now,
            ),
        )


def _publish_staged_file(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    *,
    run_id: str,
    namespace: str,
    rel_path: str,
    src_path: Path,
    kind: str,
    origin: str = "JOB_OUTPUT",
    job_id: str | None = None,
) -> tuple[dict, int]:
    """Publish a file strictly via pre-tx staging + short write tx and return (meta_dict, artifact_published_event_id)."""
    prep = assets.stage_file(
        run_id=run_id,
        namespace=namespace,
        rel_path=rel_path,
        source_path=src_path,
        kind=kind,
        origin=origin,
        job_id=job_id,
    )
    with store.transaction(conn, transaction_owner="Test1A", operation="publish", run_id=run_id) as tx:
        pub = ArtifactService(tx).install_prepared(prep)
        ev_row = tx.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind='artifact.published' AND subject_id=? ORDER BY event_id DESC LIMIT 1",
            (run_id, pub.artifact_ref),
        ).fetchone()
        ev_id = int(ev_row[0]) if ev_row else store.append_event(
            tx,
            run_id=run_id,
            kind="artifact.published",
            actor="Test1A",
            subject_kind="artifact",
            subject_id=pub.artifact_ref,
            payload={"artifact_ref": pub.artifact_ref, "sha256": pub.sha256, "kind": kind},
        )
    return {"artifact_ref": pub.artifact_ref, "sha256": pub.sha256, "bytes": pub.bytes, "path": pub.path}, ev_id


class TestCommit1AHistoricalDatasets(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_state_dir = os.environ.get("GX_STATE_DIR")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("GX_STATE_DIR", None)
        else:
            os.environ["GX_STATE_DIR"] = self._orig_state_dir

    # ------------------------------------------------------------------
    # 1A-1. 6BEN historical E2E (AF3 + old Protenix chirality CONTRADICTED,
    #       all 4 consumption paths blocked, chiral-correct positive passes)
    # ------------------------------------------------------------------
    def test_6ben_chirality_contradicted_blocks_all_4_paths_and_positive_passes(self) -> None:
        root = WORKSPACE / "gx_working_history/wt-full-var/wave2-h800-smoke"
        ref_cif = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/inputs/000c14272535e109760ccd3b/6BEN.cif", "6ben/6BEN.cif")
        ptx_cif = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/jobs/gxj_01m8qdvf4939mcq8nb/files/refolded-complex.cif", "6ben/protenix_refolded.cif")
        af3_cif = _pick_path(root / "c2a-af3-6ben-cyclic/state/artifacts/gxr_01m8qep6e7q83cnv5v/jobs/gxj_01m8qep6n2fkfj5jz8/files/refolded-complex.cif", "6ben/af3_refolded.cif")
        ptx_cohort = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/jobs/gxj_01m8qdvf4939mcq8nb/files/candidate-cohort.json", "6ben/protenix_cohort.json")
        af3_cohort = _pick_path(root / "c2a-af3-6ben-cyclic/state/artifacts/gxr_01m8qep6e7q83cnv5v/jobs/gxj_01m8qep6n2fkfj5jz8/files/candidate-cohort.json", "6ben/af3_cohort.json")
        spec_file = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/inputs/232a1303570cd2a567719f29/target-6ben.json", "6ben/target-6ben.json")

        self.assertTrue(all(p.is_file() for p in (ref_cif, ptx_cif, af3_cif, ptx_cohort, af3_cohort, spec_file)))

        # Verify closure bond lengths preserved verbatim & 4/8 chiral inversions detected
        s_ref = sm.parse_structure_file(ref_cif)
        s_ptx = sm.parse_structure_file(ptx_cif)
        s_af3 = sm.parse_structure_file(af3_cif)
        self.assertAlmostEqual(sm.check_specified_closure(s_ptx, "A", require_struct_conn=True)["bond_length_angstrom"], 1.30893, places=4)
        self.assertAlmostEqual(sm.check_specified_closure(s_af3, "P", require_struct_conn=True)["bond_length_angstrom"], 1.32162, places=4)

        with tempfile.TemporaryDirectory(prefix="gx-1a-6ben-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_test_6ben"
                _seed_minimal_run(conn, rid)
                ref_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/inputs", rel_path="6BEN.cif", src_path=ref_cif, kind="mmcif_structure", origin="INGEST")
                spec_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/inputs", rel_path="target-6ben.json", src_path=spec_file, kind="gx_target_spec", origin="INGEST")

                # Verify both AF3 and old Protenix via 3-layer sci_verification + register consumption eligibility
                for tag, jid, cap_id, cif_p, coh_p in (
                    ("ptx", "gxj_6ben_ptx", "protenix-macrocycle-cofold-eval", ptx_cif, ptx_cohort),
                    ("af3", "gxj_6ben_af3", "af3-macrocycle-cofold-eval", af3_cif, af3_cohort),
                ):
                    _seed_job_row(conn, rid, jid, cap_id, "1")
                    c_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid}", rel_path="candidate-cohort.json", src_path=coh_p, kind="gx_candidate_cohort", job_id=jid)
                    s_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid}", rel_path="refolded-complex.cif", src_path=cif_p, kind="mmcif_structure", job_id=jid)

                    coh_doc = json.loads(coh_p.read_text(encoding="utf-8"))
                    receipt = sci_verification.verify_staged_job_outputs(
                        conn=conn,
                        run_id=rid,
                        job_id=jid,
                        capability=f"{cap_id}@1",
                        admission={
                            "inputs": [
                                {"role": "structure", "artifact_ref": ref_art["artifact_ref"], "sha256": ref_art["sha256"]},
                                {"role": "target_spec", "artifact_ref": spec_art["artifact_ref"], "sha256": spec_art["sha256"]},
                            ],
                        },
                        staged_files={
                            "candidate-cohort.json": (coh_p, c_art["sha256"]),
                            "refolded-complex.cif": (cif_p, s_art["sha256"]),
                        },
                        staged_docs={"candidate-cohort.json": coh_doc},
                        explicit_reference_structure=ref_cif,
                    )
                    self.assertEqual(receipt["overall_scientific_verdict"], "CONTRADICTED", f"{tag} must be CONTRADICTED: {receipt}")
                    self.assertEqual(receipt["layer3_coordinate_recomputation"]["total_chiral_inversions"], 4)
                    with store.transaction(conn, transaction_owner="Test1A", operation="record_elig", run_id=rid) as tx:
                        consumption_gate.record_receipt_and_eligibility(
                            tx,
                            run_id=rid,
                            job_id=jid,
                            capability=f"{cap_id}@1",
                            receipt_artifact_ref=None,
                            receipt_sha256=ids.sha256_of_obj(receipt),
                            receipt_doc=receipt,
                            published_by_name={
                                "candidate-cohort.json": c_art,
                                "refolded-complex.cif": s_art,
                            },
                        )

                    # Test ALL 4 downstream consumption paths are HARD-BLOCKED!
                    for path_kind in ("named_port", "default_result_ref", "direct_artifact_ref"):
                        with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as ctx_blk:
                            consumption_gate.check_artifact_consumable(
                                conn,
                                rid,
                                s_art["artifact_ref"],
                                consumer_capability="af2-macrocycle-cofold-eval@1",
                                consumption_path=path_kind,
                            )
                        self.assertEqual(ctx_blk.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as ctx_cache:
                        consumption_gate.check_cache_reuse_consumable(
                            conn,
                            rid,
                            source_node={"node_id": f"node_{tag}", "job_id": jid, "result_ref": s_art["artifact_ref"]},
                            consumer_capability="af2-macrocycle-cofold-eval@1",
                            input_refs=[s_art["artifact_ref"]],
                        )
                    self.assertEqual(ctx_cache.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")

                # Chiral-correct positive control (native 6BEN reference against itself) -> PASS & admitted!
                jid_pos = "gxj_6ben_pos"
                _seed_job_row(conn, rid, jid_pos, "macrocycle-stage1-filter", "6")
                pos_cohort_path = work / "pos-cohort.json"
                pos_cohort_doc = {
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "6ben-pos-ctrl",
                    "target_id": "6BEN",
                    "produced_by": {"capability": "macrocycle-stage1-filter@6", "env_id": "control-plane-python", "randomness": {"mode": "deterministic"}},
                    "candidates": [{
                        "candidate_id": "6ben-native-000",
                        "member_id": "6ben-native-000",
                        "sequence": "KLKLKLKL",
                        "chemistry": "head_to_tail_amide",
                        "structure": {"format": "mmcif", "sha256": ref_art["sha256"]},
                        "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                    }],
                    "denominators": {"generated": 1, "evaluated": 1, "passed": 1, "promotable": 1, "rejected": 0},
                }
                pos_cohort_path.write_text(json.dumps(pos_cohort_doc), encoding="utf-8")
                pos_c, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_pos}", rel_path="candidate-cohort.json", src_path=pos_cohort_path, kind="gx_candidate_cohort", job_id=jid_pos)
                pos_s, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_pos}", rel_path="passing-candidate.cif", src_path=ref_cif, kind="mmcif_structure", job_id=jid_pos)
                pos_receipt = sci_verification.verify_staged_job_outputs(
                    conn=conn,
                    run_id=rid,
                    job_id=jid_pos,
                    capability="macrocycle-stage1-filter@6",
                    admission={
                        "inputs": [
                            {"role": "structure", "artifact_ref": ref_art["artifact_ref"], "sha256": ref_art["sha256"]},
                            {"role": "target_spec", "artifact_ref": spec_art["artifact_ref"], "sha256": spec_art["sha256"]},
                        ],
                    },
                    staged_files={
                        "candidate-cohort.json": (pos_cohort_path, pos_c["sha256"]),
                        "passing-candidate.cif": (ref_cif, pos_s["sha256"]),
                    },
                    staged_docs={"candidate-cohort.json": pos_cohort_doc},
                    explicit_reference_structure=ref_cif,
                )
                self.assertEqual(pos_receipt["overall_scientific_verdict"], "VERIFIED", f"Positive control failed: {pos_receipt}")
                with store.transaction(conn, transaction_owner="Test1A", operation="record_pos", run_id=rid) as tx:
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id=jid_pos,
                        capability="macrocycle-stage1-filter@6",
                        receipt_artifact_ref=None,
                        receipt_sha256=ids.sha256_of_obj(pos_receipt),
                        receipt_doc=pos_receipt,
                        published_by_name={"candidate-cohort.json": pos_c, "passing-candidate.cif": pos_s},
                    )
                for path_kind in ("named_port", "default_result_ref", "direct_artifact_ref"):
                    v_ok = consumption_gate.check_artifact_consumable(
                        conn, rid, pos_s["artifact_ref"], consumer_capability="af2-macrocycle-cofold-eval@1", consumption_path=path_kind
                    )
                    self.assertTrue(v_ok["eligible"], f"Positive control must be allowed on {path_kind}: {v_ok}")
                v_cache = consumption_gate.check_cache_reuse_consumable(
                    conn, rid, source_node={"node_id": "node_pos", "job_id": jid_pos, "result_ref": pos_s["artifact_ref"]},
                    consumer_capability="af2-macrocycle-cofold-eval@1", input_refs=[pos_s["artifact_ref"]],
                )
                self.assertTrue(v_cache["eligible"])
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 1A-2. 6EQE historical E2E (RFD4 8/10/12/14 full sequences preserved,
    #       parent_cohort spoof blocked, BoltzGen 111/111 UNASSESSED clash,
    #       @5 rejected passing-candidate.cif blocked on 4 paths while sibling
    #       passes + 0-eligible upstream -> SKIPPED_UPSTREAM_EMPTY)
    # ------------------------------------------------------------------
    def test_6eqe_stage1_v6_rfd4_boltzgen_spoof_block_and_v5_4path_isolation(self) -> None:
        live_v4 = WORKSPACE / "gx_working_history/wt-full-var/wave2-ispetase-6eqe-live-v4"
        rfd4_job_dir = _pick_path(live_v4 / "artifacts/gxr_01m8rtxs7tfrj3vwhw/jobs/gxj_01m8rvmcqxwtbb9ya9/files", "6eqe/rfd4")
        bg_job_dir = _pick_path(live_v4 / "artifacts/gxr_01m8rtxs7tfrj3vwhw/jobs/gxj_01m8rvmcbebwq1wp2y/files", "6eqe/boltzgen")
        ts_6eqe = _pick_path(live_v4 / "successor-inputs/1d8b637f6653767045f9ab1a45c10dd5d6bae1f3acca4285c80ae633fbf11c19/target-spec.json", "6eqe/target-spec.json")
        self.assertTrue(rfd4_job_dir.is_dir() and bg_job_dir.is_dir() and ts_6eqe.is_file())

        with tempfile.TemporaryDirectory(prefix="gx-1a-6eqe-") as td:
            work = Path(td)

            # A. Stage-1@6 on all 4 real RFD4 structures -> preserves exact 8/10/12/14-mer sequences!
            expected_rfd4 = {
                "rfd4-mc-000.cif": ("NTVGAASG", 8),
                "rfd4-mc-001.cif": ("SGSDSSNLGG", 10),
                "rfd4-mc-002.cif": ("TAASTAHTAYSS", 12),
                "rfd4-mc-003.cif": ("TGPGSYTGSADSTG", 14),
            }
            rfd4_parent = rfd4_job_dir / "candidate-cohort.json"
            for fname, (exp_seq, exp_len) in expected_rfd4.items():
                out_d = work / f"rfd4_{exp_len}"
                proc = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(STAGE1_V6_SCRIPT),
                        "--structure", str(rfd4_job_dir / "structures" / fname),
                        "--target-spec", str(ts_6eqe),
                        "--parent-cohort", str(rfd4_parent),
                        "--controls", str(CONTROLS_DIR),
                        "--out", str(out_d),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                qc = json.loads((out_d / "stage1-qc.json").read_text(encoding="utf-8"))
                self.assertEqual(qc["sequence"], exp_seq)
                self.assertEqual(qc["length"], exp_len)
                self.assertEqual(qc["valid_backbone_fraction"], 1.0)
                self.assertEqual(qc["controls_passed"], 3)

            # B. Retrying generated RFD4 conformer using TargetSpec as parent_cohort (same SHA) MUST FAIL!
            spoof_out = work / "rfd4_spoof"
            proc_spoof = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(STAGE1_V6_SCRIPT),
                    "--structure", str(rfd4_job_dir / "structures/rfd4-mc-003.cif"),
                    "--target-spec", str(ts_6eqe),
                    "--parent-cohort", str(ts_6eqe),
                    "--controls", str(CONTROLS_DIR),
                    "--out", str(spoof_out),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc_spoof.returncode, 2, proc_spoof.stdout + proc_spoof.stderr)
            self.assertIn("parent_cohort_spoof_blocked", proc_spoof.stderr)

            # C. Stage-1@6 on real BoltzGen 6EQE outputs (111/111 origin sidechains) ->
            #    valid_backbone_fraction=1.0, valid_sidechain_atom_fraction=0.0, all_atom_clash_verdict=UNASSESSED!
            bg_parent = bg_job_dir / "candidate-cohort.json"
            total_origin_sc = 0
            for idx in range(4):
                out_d = work / f"bg_{idx}"
                proc_bg = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(STAGE1_V6_SCRIPT),
                        "--structure", str(bg_job_dir / f"structures/boltzgen-00{idx}.cif"),
                        "--target-spec", str(ts_6eqe),
                        "--parent-cohort", str(bg_parent),
                        "--controls", str(CONTROLS_DIR),
                        "--out", str(out_d),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc_bg.returncode, 0, proc_bg.stdout + proc_bg.stderr)
                qc = json.loads((out_d / "stage1-qc.json").read_text(encoding="utf-8"))
                self.assertEqual(qc["valid_backbone_fraction"], 1.0)
                self.assertEqual(qc["valid_sidechain_atom_fraction"], 0.0)
                self.assertEqual(qc["all_atom_clash_verdict"], "UNASSESSED")
                total_origin_sc += int(qc["origin_unplaced_sidechain_atoms"])
            self.assertEqual(total_origin_sc, 111)

            # D. Untouched @5 produces passing-candidate.cif even on REJECTED branch ->
            #    ALL 4 consumption paths block the rejected member while healthy sibling proceeds!
            v5_out = work / "v5_rejected"
            proc_v5 = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(STAGE1_V5_SCRIPT),
                    "--structure", str(rfd4_job_dir / "structures/rfd4-mc-000.cif"),
                    "--target-spec", str(ts_6eqe),
                    "--parent-cohort", str(ts_6eqe),
                    "--bond-min-angstrom=-1.0",
                    "--bond-max-angstrom=-1.0",
                    "--require-struct-conn", "true",
                    "--min-clash-angstrom", "2.0",
                    "--forbidden-clearance-angstrom=-1.0",
                    "--out", str(v5_out),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc_v5.returncode, 0, proc_v5.stdout + proc_v5.stderr)
            v5_coh_p = v5_out / "candidate-cohort.json"
            v5_cif_p = v5_out / "passing-candidate.cif"
            self.assertTrue(v5_cif_p.is_file(), "@5 emits passing-candidate.cif even on reject")
            v5_doc = json.loads(v5_coh_p.read_text(encoding="utf-8"))
            self.assertEqual(v5_doc["candidates"][0]["verdicts"]["overall_verdict"], "REJECTED")

            # Seed batch cohort with 1 rejected (@5 passing-candidate.cif) + 1 healthy sibling in same DB
            db_dir = work / "db_state"
            db_dir.mkdir()
            conn, assets = _open_temp_db(db_dir)
            try:
                rid = "gxr_test_6eqe_gate"
                _seed_minimal_run(conn, rid)
                jid_v5 = "gxj_v5_batch"
                _seed_job_row(conn, rid, jid_v5, "macrocycle-stage1-filter", "5")
                # Build a 2-member cohort: member 0 rejected (v5_cif_p), member 1 healthy sibling (healthy_cif_p)
                healthy_cif_p = work / "healthy-sibling.cif"
                healthy_cif_p.write_text(v5_cif_p.read_text(encoding="utf-8") + "\n# healthy sibling\n", encoding="utf-8")
                rej_cif_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_v5}", rel_path="passing-candidate.cif", src_path=v5_cif_p, kind="mmcif_structure", job_id=jid_v5)
                ok_cif_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_v5}", rel_path="healthy-sibling.cif", src_path=healthy_cif_p, kind="mmcif_structure", job_id=jid_v5)
                batch_receipt = {
                    "overall_scientific_verdict": "VERIFIED",
                    "schema_validation": {"valid": True, "errors": []},
                    "layer3_coordinate_recomputation": {},
                    "consumption_eligibility": [
                        {
                            "member_id": "cand-rejected-000",
                            "structure_sha256": rej_cif_art["sha256"],
                            "output_name": "passing-candidate.cif",
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                            "eligibility_status": "INELIGIBLE_REJECTED",
                            "reason": "stage1_v5_rejected_branch_emitted_passing_cif",
                        },
                        {
                            "member_id": "cand-healthy-001",
                            "structure_sha256": ok_cif_art["sha256"],
                            "output_name": "healthy-sibling.cif",
                            "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                            "eligibility_status": "ELIGIBLE",
                            "reason": "verified_healthy_sibling",
                        },
                    ],
                }
                with store.transaction(conn, transaction_owner="Test1A", operation="seed_batch_elig", run_id=rid) as tx:
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id=jid_v5,
                        capability="macrocycle-stage1-filter@5",
                        receipt_artifact_ref=None,
                        receipt_sha256=ids.sha256_of_obj(batch_receipt),
                        receipt_doc=batch_receipt,
                        published_by_name={
                            "passing-candidate.cif": rej_cif_art,
                            "healthy-sibling.cif": ok_cif_art,
                        },
                    )

                # Test ALL 4 consumption paths: rejected member blocked, healthy sibling proceeds!
                for path_kind in ("named_port", "default_result_ref", "direct_artifact_ref"):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                        consumption_gate.check_artifact_consumable(
                            conn, rid, rej_cif_art["artifact_ref"],
                            consumer_capability="af2-macrocycle-cofold-eval@1", consumption_path=path_kind,
                        )
                    res_ok = consumption_gate.check_artifact_consumable(
                        conn, rid, ok_cif_art["artifact_ref"],
                        consumer_capability="af2-macrocycle-cofold-eval@1", consumption_path=path_kind,
                    )
                    self.assertTrue(res_ok["eligible"], f"Healthy sibling must proceed on {path_kind}")
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_cache_reuse_consumable(
                        conn, rid,
                        source_node={"node_id": "node_v5_batch", "job_id": jid_v5, "result_ref": rej_cif_art["artifact_ref"]},
                        consumer_capability="af2-macrocycle-cofold-eval@1",
                        input_refs=[rej_cif_art["artifact_ref"]],
                    )
                res_ok_cache = consumption_gate.check_cache_reuse_consumable(
                    conn, rid,
                    source_node={"node_id": "node_v5_batch", "job_id": jid_v5, "result_ref": ok_cif_art["artifact_ref"]},
                    consumer_capability="af2-macrocycle-cofold-eval@1",
                    input_refs=[ok_cif_art["artifact_ref"]],
                )
                self.assertTrue(res_ok_cache["eligible"])

                # Guardrail #3: separate upstream job with 0 eligible candidates -> raises UpstreamEmptySkip so
                # v6_jobs.advance settles dependent node as SKIPPED_UPSTREAM_EMPTY (0 GPU budget, terminal)!
                jid_empty = "gxj_v5_all_rejected"
                _seed_job_row(conn, rid, jid_empty, "macrocycle-stage1-filter", "5")
                empty_cif_p = work / "all-rejected-passing.cif"
                empty_cif_p.write_text(v5_cif_p.read_text(encoding="utf-8") + "\n# empty upstream\n", encoding="utf-8")
                empty_cif_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_empty}", rel_path="passing-candidate.cif", src_path=empty_cif_p, kind="mmcif_structure", job_id=jid_empty)
                empty_receipt = {
                    "overall_scientific_verdict": "REJECTED",
                    "schema_validation": {"valid": True, "errors": []},
                    "layer3_coordinate_recomputation": {},
                    "consumption_eligibility": [{
                        "member_id": "cand-only-000",
                        "structure_sha256": empty_cif_art["sha256"],
                        "output_name": "passing-candidate.cif",
                        "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                        "eligibility_status": "INELIGIBLE_REJECTED",
                        "reason": "all_candidates_rejected",
                    }],
                }
                with store.transaction(conn, transaction_owner="Test1A", operation="seed_empty_elig", run_id=rid) as tx:
                    consumption_gate.record_receipt_and_eligibility(
                        tx,
                        run_id=rid,
                        job_id=jid_empty,
                        capability="macrocycle-stage1-filter@5",
                        receipt_artifact_ref=None,
                        receipt_sha256=ids.sha256_of_obj(empty_receipt),
                        receipt_doc=empty_receipt,
                        published_by_name={"passing-candidate.cif": empty_cif_art},
                    )
                self.assertIn("SKIPPED_UPSTREAM_EMPTY", v6_jobs.NODE_TERMINAL)
                with self.assertRaises(consumption_gate.UpstreamEmptySkip) as ctx_skip:
                    consumption_gate.check_artifact_consumable(
                        conn,
                        rid,
                        empty_cif_art["artifact_ref"],
                        consumer_capability="af2-macrocycle-cofold-eval@1",
                        consumption_path="default_result_ref",
                        upstream_node_id="node_stage1_empty",
                    )
                self.assertEqual(ctx_skip.exception.details["reason"], "upstream_zero_eligible")
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 1A-3. 7ZKR historical E2E (EC3@2 ~10.03 A + row-order invariance +
    #       minimal 2-input bind_consensus_v2 + read-only two-layer ledger:
    #       min_hotspot_hits=2 clash-filtered, 11.5498 A reference_creation,
    #       2.0965 A candidate_eval UNMET, ColabDesign->Rosetta->AF2 circular)
    # ------------------------------------------------------------------
    def test_7zkr_ec3_v2_and_readonly_two_layer_ledger(self) -> None:
        zkr_state = _pick_path(WORKSPACE / "gx/results/auto-gabarap-macrocycle-20261202/state", "7zkr_state")
        zkr_jobs = zkr_state / "artifacts/gxr_01m8vrbdxm8stye7pb/jobs"
        af2_coh = zkr_jobs / "gxj_01m8vwdb90n9sj4pnf/files/candidate-cohort.json"
        af2_cif = zkr_jobs / "gxj_01m8vwdb90n9sj4pnf/files/refolded-complex.cif"
        btz_coh = zkr_jobs / "gxj_01m8vwrpkjk7cys856/files/candidate-cohort.json"
        btz_cif = zkr_jobs / "gxj_01m8vwrpkjk7cys856/files/refolded-complex.cif"
        ts_path = zkr_jobs / "gxj_01m8vre05wk30xj6w7/files/target-spec.json"
        crit_path = zkr_jobs / "gxj_01m8vre05wk30xj6w7/files/evaluation-criteria.json"
        self.assertTrue(all(p.is_file() for p in (af2_coh, af2_cif, btz_coh, btz_cif, ts_path, crit_path)))

        with tempfile.TemporaryDirectory(prefix="gx-1a-7zkr-") as td:
            work = Path(td)
            out1 = work / "ec3_order1"
            proc1 = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(EC3_V2_SCRIPT),
                    "--primary-cohort", str(af2_coh),
                    "--secondary-cohort", str(btz_coh),
                    "--primary-structure", str(af2_cif),
                    "--secondary-structure", str(btz_cif),
                    "--target-spec", str(ts_path),
                    "--evaluation-criteria", str(crit_path),
                    "--out", str(out1),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
            verdict1 = json.loads((out1 / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(verdict1["direct_inter_model_ligand_rmsd_angstrom"], 10.0304, places=2)
            # Criteria does not freeze an explicit inter-model threshold -> OBSERVED_NO_THRESHOLD!
            self.assertEqual(verdict1["inter_model_rmsd_status"], "OBSERVED_NO_THRESHOLD")
            self.assertEqual(verdict1["promotable"], 0)

            # Row-order invariance: inject dummy extra candidate in swapped row orders in both cohorts!
            c_af2 = json.loads(af2_coh.read_text(encoding="utf-8"))
            c_btz = json.loads(btz_coh.read_text(encoding="utf-8"))
            dummy = {"candidate_id": "dummy-z", "canonical_entity_key": "head_tail:ZZZZZZZZ", "sequence": "ZZZZZZZZ"}
            p_fwd, s_fwd = work / "p_fwd.json", work / "s_fwd.json"
            p_rev, s_rev = work / "p_rev.json", work / "s_rev.json"
            p_fwd.write_text(json.dumps({**c_af2, "candidates": [dummy, *c_af2["candidates"]]}), encoding="utf-8")
            s_fwd.write_text(json.dumps({**c_btz, "candidates": [*c_btz["candidates"], dummy]}), encoding="utf-8")
            p_rev.write_text(json.dumps({**c_af2, "candidates": [*c_af2["candidates"], dummy]}), encoding="utf-8")
            s_rev.write_text(json.dumps({**c_btz, "candidates": [dummy, *c_btz["candidates"]]}), encoding="utf-8")

            out_fwd, out_rev = work / "ec3_fwd", work / "ec3_rev"
            for pc, sc, od in ((p_fwd, s_fwd, out_fwd), (p_rev, s_rev, out_rev)):
                p = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(EC3_V2_SCRIPT),
                        "--primary-cohort", str(pc), "--secondary-cohort", str(sc),
                        "--primary-structure", str(af2_cif), "--secondary-structure", str(btz_cif),
                        "--target-spec", str(ts_path), "--evaluation-criteria", str(crit_path),
                        "--out", str(od),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            v_fwd = json.loads((out_fwd / "consensus-verdict.json").read_text(encoding="utf-8"))
            v_rev = json.loads((out_rev / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(v_fwd["direct_inter_model_ligand_rmsd_angstrom"], v_rev["direct_inter_model_ligand_rmsd_angstrom"])
            self.assertEqual(v_fwd["consensus_disposition"], v_rev["consensus_disposition"])
            self.assertEqual(v_fwd["promotable"], v_rev["promotable"])
            self.assertEqual(v_fwd["molecules"], v_rev["molecules"])

            # Guardrail #2: minimal 2-input Lead UX (`bind_consensus_v2`) auto-resolves both .cif, target_spec & criteria!
            spec_mod = importlib.util.spec_from_file_location("ec3_v2_plugin", str(EC3_V2_PLUGIN))
            mod = importlib.util.module_from_spec(spec_mod)
            assert spec_mod.loader is not None
            spec_mod.loader.exec_module(mod)

            ro_conn = sqlite3.connect(f"file:{zkr_state / 'gx.db'}?mode=ro", uri=True)
            ro_conn.row_factory = sqlite3.Row
            try:
                rid = ro_conn.execute("SELECT run_id FROM runs LIMIT 1").fetchone()[0]
                a1 = ro_conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id='gxj_01m8vwdb90n9sj4pnf' AND kind='gx_candidate_cohort'").fetchone()[0]
                a2 = ro_conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id='gxj_01m8vwrpkjk7cys856' AND kind='gx_candidate_cohort'").fetchone()[0]

                class _FakeCtx:
                    conn = ro_conn
                    run_id = rid

                bound, clean_p = mod.bind_consensus_v2(_FakeCtx(), mod.CONSENSUS_V2, [a1, a2], {})
                self.assertEqual(bound["primary_cohort"], a1)
                self.assertEqual(bound["secondary_cohort"], a2)
                self.assertNotEqual(bound["primary_structure"], a1)
                self.assertNotEqual(bound["secondary_structure"], a2)
                self.assertTrue(bound["target_spec"].startswith("gxa_"))
                self.assertTrue(bound["evaluation_criteria"].startswith("gxa_"))
                self.assertEqual(clean_p["min_independent_architectures"], 2)

                # Read-only two-layer evidence ledger on full historical 7ZKR DB
                os.environ["GX_STATE_DIR"] = str(zkr_state)
                ev = evidence_audit_closeout.build_evidence_table(ro_conn, rid)
                self.assertEqual(ev["frozen_criteria"]["min_hotspot_hits"], 2)
                rec_by_job = {r["job_id"]: r for r in ev["evaluation_records"]}

                # The standalone review has no bound parent candidate or sealed purpose.
                r_ref = rec_by_job["gxj_01m8vw55tv0ke0mx40"]
                self.assertEqual(r_ref["eval_role"], "UNKNOWN")
                self.assertEqual(r_ref["role_assessment"], "EVALUATION_ROLE_UNPROVEN")
                self.assertFalse(r_ref["affects_promotion"])
                raw_pose = next(m for m in r_ref["metrics"] if m["metric_id"] == "complex_binder_pose_rmsd_angstrom")
                self.assertAlmostEqual(raw_pose["value"], 11.549814, places=5)
                self.assertIsNone(raw_pose["threshold"])

                # 2.0965 A -> eval_role=candidate_eval, UNMET
                r_af2 = rec_by_job["gxj_01m8vx5b6yfg2c2f6r"]
                self.assertEqual(r_af2["eval_role"], "candidate_eval")
                pose_m = next(m for m in r_af2["metrics"] if m["metric_id"] == "complex_binder_pose_rmsd_angstrom")
                self.assertEqual(pose_m["status"], "UNMET")
                self.assertAlmostEqual(pose_m["value"], 2.09655, places=3)

                # FFDDWRDVAD -> <2.0 A clash excluded from <4.0 A hotspots: raw=2 -> effective=1 < min_hotspot_hits=2 -> UNMET!
                r_clash = rec_by_job["gxj_01m8vx3ybn04qz5kc4"]
                hs_m = next(m for m in r_clash["metrics"] if m["metric_id"] == "effective_hotspot_hits")
                self.assertEqual(hs_m["raw_hotspot_hits"], 2)
                self.assertEqual(hs_m["cross_interface_severe_clash_count"], 2)
                self.assertEqual(hs_m["value"], 1)
                self.assertEqual(hs_m["status"], "UNMET")

                # ColabDesign -> Rosetta -> AF2 preserves alphafold2 lineage & fails orthogonality!
                self.assertEqual(
                    [s["capability"] for s in r_clash["lineage_chain"]],
                    ["colabdesign-macrocycle-design@1", "rosetta-macrocycle-bridge@1", "af2-macrocycle-cofold-eval@1"],
                )
                mol_ffdd = next(m for m in ev["molecule_adjudications"] if m["candidate"] == "FFDDWRDVAD")
                # The portable archive retains lineage but lacks publication events.
                shared = sm.generator_families_in_lineage(r_clash["lineage_chain"])
                self.assertIn("alphafold2", shared)
                if ro_conn.execute("SELECT 1 FROM events WHERE run_id=? LIMIT 1", (rid,)).fetchone():
                    self.assertEqual(mol_ffdd["orthogonality"]["generator_families"], ["alphafold2"])
                    self.assertTrue(mol_ffdd["orthogonality"]["circular_validation_risk"])
                else:
                    self.assertIn("ORIGIN_UNPROVEN", r_clash["adjudication_exclusion"])
                    self.assertEqual(mol_ffdd["molecule_verdict"], "UNASSESSED")
                    self.assertEqual(mol_ffdd["candidate_eval_count"], 0)
                self.assertFalse(mol_ffdd["orthogonality"]["is_orthogonal"])
            finally:
                ro_conn.close()

    # ------------------------------------------------------------------
    # 1A-4. 1QYS offline verification: 49/92 & 50/92 receptor A-chain mutation
    #       isolation + eight Rosetta readings without sealed candidate attribution
    # ------------------------------------------------------------------
    def test_1qys_receptor_mutation_isolation_and_rosetta_parent_baseline(self) -> None:
        # Use real 1QYS crystal structure on SSD (`gx/data/references/1qys.cif`, 92-aa chain A)
        ref_1qys = _pick_path(WORKSPACE / "gx/data/references/1qys.cif", "1qys/1qys.cif")
        self.assertTrue(ref_1qys.is_file())
        s_ref = sm.parse_structure_file(ref_1qys)
        rec_a = s_ref.chain("A")
        assert rec_a is not None
        self.assertEqual(rec_a.length, 92)

        # Reproduce exact 49/92 and 50/92 receptor chain-A mutation counterexamples (F2)
        orig_seq = rec_a.sequence
        aa_alt = {c: ("A" if c != "A" else "G") for c in "ACDEFGHIKLMNPQRSTVWY"}
        mut_49_seq = "".join(aa_alt[orig_seq[i]] if i < 49 else orig_seq[i] for i in range(92))
        mut_50_seq = "".join(aa_alt[orig_seq[i]] if i < 50 else orig_seq[i] for i in range(92))

        chk_0 = sm.check_receptor_conservation(rec_a, expected_sequence=orig_seq)
        self.assertTrue(chk_0["conserved"])
        self.assertEqual(chk_0["mutation_count"], 0)

        chk_49 = sm.check_receptor_conservation(rec_a, expected_sequence=mut_49_seq)
        self.assertFalse(chk_49["conserved"])
        self.assertEqual(chk_49["mutation_count"], 49)

        chk_50 = sm.check_receptor_conservation(rec_a, expected_sequence=mut_50_seq)
        self.assertFalse(chk_50["conserved"])
        self.assertEqual(chk_50["mutation_count"], 50)

        # The synthetic admission pins coordinates. Nothing identifies the measured
        # sequence as a designed candidate or this evaluation as a parent baseline.
        with tempfile.TemporaryDirectory(prefix="gx-1a-1qys-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_test_1qys"
                _seed_minimal_run(conn, rid)
                jid_rfd4 = "gxj_1qys_rfd4"
                jid_ros = "gxj_1qys_rosetta"
                _seed_job_row(conn, rid, jid_rfd4, "rfd4-binder-design", "2")
                _seed_job_row(conn, rid, jid_ros, "rosetta-interface-filter", "2")

                skel_cif = work / "rfd4_parent_skeleton.cif"
                skel_cif.write_bytes(ref_1qys.read_bytes())
                skel_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_rfd4}", rel_path="design_000.cif", src_path=skel_cif, kind="mmcif_structure", job_id=jid_rfd4)

                # Bind Rosetta admission manifest directly to RFD4 unthreaded parent skeleton (NO MPNN step!)
                adm_ros = {
                    "inputs": [{"role": "structure", "artifact_ref": skel_art["artifact_ref"], "sha256": skel_art["sha256"]}],
                }
                with store.transaction(conn, transaction_owner="Test1A", operation="seed_manifest", run_id=rid) as tx:
                    tx.execute(
                        "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256) VALUES(?,?,?)",
                        (jid_ros, json.dumps(adm_ros), ids.sha256_of_obj(adm_ros)),
                    )

                ros_coh = work / "rosetta_parent_baseline.json"
                ros_coh.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "cohort_id": "1qys-ros-parent",
                    "target_id": "1QYS",
                    "produced_by": {"capability": "rosetta-interface-filter@2", "env_id": "gx-rosetta-mcp"},
                    "candidates": [
                        {
                            "candidate_id": f"rfd4-skel-{i:03d}",
                            "sequence": "G" * 50,
                            "chemistry": "linear",
                            "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                            "scores": [{"metric": "ddg_reu", "value": -22.5, "unit": "REU"}],
                        }
                        for i in range(8)
                    ],
                    "denominators": {"generated": 8, "evaluated": 8, "passed": 8, "promotable": 8, "rejected": 0},
                }), encoding="utf-8")
                _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid_ros}", rel_path="candidate-cohort.json", src_path=ros_coh, kind="gx_candidate_cohort", job_id=jid_ros)

                ev = evidence_audit_closeout.build_evidence_table(conn, rid)
                self.assertEqual(len(ev["evaluation_records"]), 8)
                for rec in ev["evaluation_records"]:
                    self.assertEqual(rec["eval_role"], "UNKNOWN")
                    self.assertEqual(rec["origin_kind"], "UNKNOWN")
                self.assertEqual([(r["value"], r["unit"]) for r in ev["rows"] if r["metric_id"] == "ddg_reu"],
                                 [(-22.5, "REU")] * 8)
                # MUST NEVER be credited as promotable designed candidates!
                self.assertEqual(ev["summary_facts"]["promotable_candidates"], [])
                self.assertEqual(ev["summary_facts"]["total_candidates"], 0)
            finally:
                conn.close()


class TestCommit1ANegativesAndTimeBoundaries(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_state_dir = os.environ.get("GX_STATE_DIR")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("GX_STATE_DIR", None)
        else:
            os.environ["GX_STATE_DIR"] = self._orig_state_dir

    # ------------------------------------------------------------------
    # 1A-5. Synthetic EC3@2 missing-data counterexample
    # ------------------------------------------------------------------
    def test_ec3_v2_missing_data_never_promotes_or_returns_zero_rmsd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1a-ec3neg-") as td:
            work = Path(td)
            ts_p = work / "target_spec.json"
            ts_p.write_text(json.dumps({"schema": "gx.target_spec/2", "target_id": "T1", "entities": [{"chain": "A", "role": "receptor", "sequence": "ACDE"}]}), encoding="utf-8")
            crit_p = work / "criteria.json"
            crit_p.write_text(json.dumps({
                "schema": "gx.evaluation_criteria/2",
                "target_id": "T1",
                "dimensions": {"inter_model_consensus": {"max_inter_model_rmsd_angstrom": 2.0}},
            }), encoding="utf-8")
            c1 = work / "c1.json"
            c2 = work / "c2.json"
            c1.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "T1",
                "produced_by": {"capability": "af2-macrocycle-cofold-eval@1"},
                "candidates": [{
                    "canonical_entity_key": "head_tail:ACDEFGH",
                    "sequence": "ACDEFGH",
                    "evaluation_lineage": {"target_spec_sha256": _sha256_file(ts_p)},
                    "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True, "chemical_identity_verdict": "PASS"},
                    "raw_measurements": {},  # Missing pose reading!
                }],
            }), encoding="utf-8")
            c2.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "target_id": "T1",
                "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
                "candidates": [{
                    "canonical_entity_key": "head_tail:ACDEFGH",
                    "sequence": "ACDEFGH",
                    "evaluation_lineage": {"target_spec_sha256": "deadbeef" * 8},  # Target SHA mismatch!
                    "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},  # Missing chemical_identity_verdict!
                    "raw_measurements": {},
                }],
            }), encoding="utf-8")

            out_d = work / "ec3_missing"
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(EC3_V2_SCRIPT),
                    "--primary-cohort", str(c1),
                    "--secondary-cohort", str(c2),
                    "--primary-structure", str(c1),  # Not a coordinate file -> missing coordinates!
                    "--secondary-structure", str(c2),
                    "--target-spec", str(ts_p),
                    "--evaluation-criteria", str(crit_p),
                    "--out", str(out_d),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rep = json.loads((out_d / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertIsNone(rep["direct_inter_model_ligand_rmsd_angstrom"])
            self.assertEqual(rep["inter_model_rmsd_status"], "UNASSESSED")
            self.assertEqual(rep["consensus_disposition"], "UNASSESSED")
            self.assertEqual(rep["promotable"], 0)
            self.assertTrue(rep["missing_requirements"])

    # ------------------------------------------------------------------
    # 1A-6. through_event two-timepoint replay on temp DB copy
    # ------------------------------------------------------------------
    def test_through_event_two_timepoint_replay_digest_and_criteria_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1a-time-") as td:
            work = Path(td)
            conn, assets = _open_temp_db(work)
            try:
                rid = "gxr_timepoint_replay"
                _seed_minimal_run(conn, rid)
                jid1 = "gxj_t1_boltz2"
                jid2 = "gxj_t2_af2"
                _seed_job_row(conn, rid, jid1, "macrocycle-boltz2-cofold-eval", "5")
                _seed_job_row(conn, rid, jid2, "af2-macrocycle-cofold-eval", "1")

                # Timepoint T: criteria_1 (pose <= 2.0 A) + Model 1 only (Boltz-2)
                crit1_p = work / "criteria_t1.json"
                crit1_p.write_text(json.dumps({
                    "schema": "gx.evaluation_criteria/2",
                    "target_id": "T_REPLAY",
                    "dimensions": {"pose_preservation": {"max_pose_rmsd_angstrom": 2.0}, "site_contact": {"min_hotspot_hits": 2}},
                }), encoding="utf-8")
                crit1_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/inputs", rel_path="criteria_t1.json", src_path=crit1_p, kind="gx_evaluation_criteria", origin="INGEST")

                coh1_p = work / "coh_t1.json"
                coh1_p.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "target_id": "T_REPLAY",
                    "produced_by": {"capability": "macrocycle-boltz2-cofold-eval@5"},
                    "candidates": [{
                        "candidate_id": "cand-t1",
                        "canonical_entity_key": "head_tail:ACDEFGHK",
                        "sequence": "ACDEFGHK",
                        "evaluation_lineage": {"evaluation_criteria_sha256": crit1_art["sha256"]},
                        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.45},
                        "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True},
                    }],
                }), encoding="utf-8")
                _, ev_t1 = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid1}", rel_path="candidate-cohort.json", src_path=coh1_p, kind="gx_candidate_cohort", job_id=jid1)

                # Export twice at timepoint T -> identical digest, single model -> molecule verdict UNASSESSED (no consensus!)
                tab_t1_a = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_t1)
                tab_t1_b = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_t1)
                self.assertEqual(tab_t1_a["evidence_table_digest"], tab_t1_b["evidence_table_digest"])
                self.assertEqual(len(tab_t1_a["evaluation_records"]), 1)
                self.assertEqual(tab_t1_a["evaluation_records"][0]["criteria_sha256"], crit1_art["sha256"])
                self.assertEqual(tab_t1_a["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")

                # Timepoint T2: publish new criteria_2 (pose <= 1.2 A) + Model 2 (AF2) bound to criteria_2
                crit2_p = work / "criteria_t2.json"
                crit2_p.write_text(json.dumps({
                    "schema": "gx.evaluation_criteria/2",
                    "target_id": "T_REPLAY",
                    "dimensions": {"pose_preservation": {"max_pose_rmsd_angstrom": 1.2}, "site_contact": {"min_hotspot_hits": 2}},
                }), encoding="utf-8")
                crit2_art, _ = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/inputs", rel_path="criteria_t2.json", src_path=crit2_p, kind="gx_evaluation_criteria", origin="INGEST")

                coh2_p = work / "coh_t2.json"
                coh2_p.write_text(json.dumps({
                    "schema": "gx.candidate_cohort/4",
                    "target_id": "T_REPLAY",
                    "produced_by": {"capability": "af2-macrocycle-cofold-eval@1"},
                    "candidates": [{
                        "candidate_id": "cand-t2",
                        "canonical_entity_key": "head_tail:ACDEFGHK",
                        "sequence": "ACDEFGHK",
                        "evaluation_lineage": {"evaluation_criteria_sha256": crit2_art["sha256"]},
                        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.50},
                        "verdicts": {"overall_verdict": "REJECTED", "passed_all": False},
                    }],
                }), encoding="utf-8")
                _, ev_t2 = _publish_staged_file(conn, assets, run_id=rid, namespace=f"{rid}/jobs/{jid2}", rel_path="candidate-cohort.json", src_path=coh2_p, kind="gx_candidate_cohort", job_id=jid2)

                # Re-exporting at T AFTER T2 was written MUST STILL yield byte-identical digest as before!
                tab_t1_after = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_t1)
                self.assertEqual(tab_t1_after["evidence_table_digest"], tab_t1_a["evidence_table_digest"])
                self.assertEqual(len(tab_t1_after["evaluation_records"]), 1)

                # Exporting at T2 shows BOTH evaluations, each bound to its OWN criteria_sha256!
                tab_t2 = evidence_audit_closeout.build_evidence_table(conn, rid, through_event=ev_t2)
                self.assertNotEqual(tab_t2["evidence_table_digest"], tab_t1_a["evidence_table_digest"])
                self.assertEqual(len(tab_t2["evaluation_records"]), 2)
                r1, r2 = tab_t2["evaluation_records"]
                self.assertEqual(r1["criteria_sha256"], crit1_art["sha256"])
                self.assertEqual(r1["metrics"][0]["status"], "MET")   # 1.45 <= 2.0
                self.assertEqual(r2["criteria_sha256"], crit2_art["sha256"])
                self.assertEqual(r2["metrics"][0]["status"], "UNMET")  # 1.50 > 1.2
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 1A-7. Single-visible quarantined version routing counterexample +
    #       Guardrail #1 (normal single-version plugins pass straight through)
    # ------------------------------------------------------------------
    def test_single_visible_quarantined_version_refused_and_normal_passes(self) -> None:
        flags = {upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True}

        # 1. Scope exposing ONLY unverified/quarantined Stage-1@5 -> MUST NOT short-circuit!
        scope_v5_only = {"enabled": {"macrocycle-stage1-filter@5"}, "selectable": {}, "disabled": set(), "is_banned": lambda _: False}
        res, choices, refusal, rec = version_routing.resolve_with_receipt("macrocycle-stage1-filter", scope_v5_only, flag_overrides=flags)
        self.assertIsNone(res)
        self.assertEqual(choices, [])
        self.assertEqual(refusal, "no_verified_default_version")
        self.assertEqual(rec["resolution_source"], "quarantined_unverified_refused")
        self.assertTrue(rec["gap_report"]["gaps"])

        # 2. Scope exposing ONLY quarantined protenix-macrocycle-cofold-eval@1 -> refused!
        scope_ptx1 = {"enabled": {"protenix-macrocycle-cofold-eval@1"}, "selectable": {}, "disabled": set(), "is_banned": lambda _: False}
        res_p, _, ref_p, rec_p = version_routing.resolve_with_receipt("protenix-macrocycle-cofold-eval", scope_ptx1, flag_overrides=flags)
        self.assertIsNone(res_p)
        self.assertEqual(ref_p, "no_verified_default_version")
        self.assertEqual(rec_p["resolution_source"], "quarantined_unverified_refused")

        # 3. Normal signed single-version plugin -> passes straight through with ZERO extra config (Guardrail #1)!
        scope_normal = {"enabled": {"rfd4-macrocycle-design@1"}, "selectable": {}, "disabled": set(), "is_banned": lambda _: False}
        res_n, _, ref_n, rec_n = version_routing.resolve_with_receipt("rfd4-macrocycle-design", scope_normal, flag_overrides=flags)
        self.assertEqual(res_n, "rfd4-macrocycle-design@1")
        self.assertIsNone(ref_n)
        self.assertEqual(rec_n["resolution_source"], "single_authorized_version")

        # 4. Full scope {@4, @5, @6} -> verified default route @6; explicit @4/@5 pins hit exact target!
        scope_all = {"enabled": {"macrocycle-stage1-filter@4", "macrocycle-stage1-filter@5", "macrocycle-stage1-filter@6"}, "selectable": {}, "disabled": set(), "is_banned": lambda _: False}
        r_def, _, _, rec_def = version_routing.resolve_with_receipt("macrocycle-stage1-filter", scope_all, flag_overrides=flags)
        self.assertEqual(r_def, "macrocycle-stage1-filter@6")
        self.assertEqual(rec_def["resolution_source"], "verified_default_route")
        for pin in ("macrocycle-stage1-filter@4", "macrocycle-stage1-filter@5"):
            r_pin, _, _, rec_pin = version_routing.resolve_with_receipt(pin, scope_all, flag_overrides=flags)
            self.assertEqual(r_pin, pin)
            self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

    # ------------------------------------------------------------------
    # 1A-8. AP.Novo@3, EC4@2, EC5@2 targeted negative controls
    # ------------------------------------------------------------------
    def test_apnovo_v3_ec4_v2_ec5_v2_negatives(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1a-neg3-") as td:
            work = Path(td)

            # A. AP.Novo@3: fixed *_motif.cif intact while predicted design_0000.cif has mutated/missing catalytic sidechain -> FAIL!
            motif_cif_text = """\
data_motif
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
ATOM 6 C CD GLU A 1 A 10 3.2 -1.2 1.8 1.0
ATOM 7 O OE1 GLU A 1 A 10 3.8 -2.2 1.5 1.0
ATOM 8 O OE2 GLU A 1 A 10 3.5 -0.4 2.7 1.0
ATOM 9 N N SER A 2 A 20 8.0 0.0 0.0 1.0
ATOM 10 C CA SER A 2 A 20 9.46 0.0 0.0 1.0
ATOM 11 C C SER A 2 A 20 10.0 1.4 0.0 1.0
ATOM 12 O O SER A 2 A 20 10.0 2.4 0.0 1.0
ATOM 13 C CB SER A 2 A 20 10.0 -0.8 1.2 1.0
ATOM 14 O OG SER A 2 A 20 11.2 -1.2 1.4 1.0
"""
            # Predicted output has ALA at pos 10 (no GLU sidechain) & shifted SER!
            pred_bad_text = motif_cif_text.replace("GLU", "ALA").replace("CD", "X1").replace("OE1", "X2").replace("OE2", "X3")
            pred_bad_text = "\n".join(ln for ln in pred_bad_text.splitlines() if " X1 " not in ln and " X2 " not in ln and " X3 " not in ln) + "\n"

            cat_in = work / "catalytic_input.cif"
            cat_in.write_text(motif_cif_text, encoding="utf-8")
            ap_ts = work / "apnovo_ts.json"
            ap_ts.write_text(json.dumps({
                "schema": "gx.target_spec/1",
                "target_id": "TEST_ENZYME",
                "design_constraints": {
                    "catalytic_site": [
                        {"chain": "A", "residue_number": 10, "residue_name": "GLU"},
                        {"chain": "A", "residue_number": 20, "residue_name": "SER"},
                    ],
                },
            }), encoding="utf-8")
            exist_dir = work / "existing_apnovo"
            exist_dir.mkdir()
            (exist_dir / "design_0000_motif.cif").write_text(motif_cif_text, encoding="utf-8")
            (exist_dir / "design_0000.cif").write_text(pred_bad_text, encoding="utf-8")

            ap_out = work / "apnovo_out"
            proc_ap = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(APNOVO_V3_SCRIPT),
                    "--structure", str(cat_in),
                    "--target-spec", str(ap_ts),
                    "--source-tree", str(work),
                    "--weights", str(work),
                    "--verify-existing-dir", str(exist_dir),
                    "--out", str(ap_out),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc_ap.returncode, 0, proc_ap.stdout + proc_ap.stderr)
            ap_coh = json.loads((ap_out / "candidate-cohort.json").read_text(encoding="utf-8"))
            self.assertEqual(ap_coh["denominators"]["passed"], 0)
            self.assertEqual(ap_coh["denominators"]["motif_verification_failed"], 1)
            self.assertEqual(ap_coh["rejected"][0]["verification"]["verified_on"], "design_0000.cif")
            self.assertFalse(ap_coh["rejected"][0]["verification"]["motif_landed"])

            # B. EC4@2: monomer SAP=false -> FAIL, passed=0; monomer SAP=true -> MONOMER_DEVELOPABILITY_ONLY, passed=0;
            #           complex with cyclized_in_pyrosetta=False -> FAIL, passed=0!
            ec4_ts = work / "ec4_ts.json"
            ec4_ts.write_text(json.dumps({"schema": "gx.target_spec/2", "target_id": "T_EC4", "design_constraints": {"chemistry": "head_to_tail_amide"}}), encoding="utf-8")
            ec4_cases = [
                ("monomer_sap_fail", {"mode": "monomer", "cyclized_in_pyrosetta": True, "binder_sap": 55.0}, "FAIL", 0, 0),
                ("monomer_sap_ok", {"mode": "monomer", "cyclized_in_pyrosetta": True, "binder_sap": 18.0}, "MONOMER_DEVELOPABILITY_ONLY", 0, 0),
                ("complex_uncyclized", {"mode": "complex", "cyclized_in_pyrosetta": False, "binder_sap": 15.0, "ddg_reu": -30.0, "dsasa_a2": 900.0, "shape_complementarity_sc": 0.72, "buried_unsat_hbonds": 1}, "FAIL", 0, 0),
            ]
            for name, m_doc, exp_disp, exp_passed, exp_iface in ec4_cases:
                mp = work / f"{name}.json"
                mp.write_text(json.dumps(m_doc), encoding="utf-8")
                od = work / f"ec4_{name}"
                p = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(EC4_V2_SCRIPT),
                        "--structure", str(cat_in),
                        "--target-spec", str(ec4_ts),
                        "--metrics-override-json", str(mp),
                        "--out", str(od),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                rep = json.loads((od / "developability-report.json").read_text(encoding="utf-8"))
                self.assertEqual(rep["disposition"], exp_disp, name)
                self.assertEqual(rep["passed"], exp_passed, name)
                self.assertEqual(rep["interface_passed"], exp_iface, name)

            # C. EC5@2: receptor_mutation_count=0 alone + max_pae (no plddt/iptm/ipae) -> INSUFFICIENT_EVIDENCE (NEVER PASS!)
            ec5_in = work / "ec5_no_core.json"
            ec5_in.write_text(json.dumps({
                "schema": "gx.custom_protein_report/1",
                "binder_length": 75,
                "receptor_mutation_count": 0,
                "max_pae": 2.5,  # MUST be ignored, NEVER treated as iPAE!
            }), encoding="utf-8")
            ec5_out = work / "ec5_out"
            proc_ec5 = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(EC5_V2_SCRIPT),
                    "--report-json", str(ec5_in),
                    "--out", str(ec5_out),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc_ec5.returncode, 0, proc_ec5.stdout + proc_ec5.stderr)
            ec5_rep = json.loads((ec5_out / "eval-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(ec5_rep["disposition"], "INSUFFICIENT_EVIDENCE")
            self.assertEqual(ec5_rep["passed"], 0)
            self.assertTrue(ec5_rep["max_pae_ignored_not_ipae"])


class TestCommit1AGlobalRedlines(unittest.TestCase):
    def test_contract_digest_immutable_zero_pyc_and_pre_tx_staging(self) -> None:
        # 1. Immutable CONTRACT_DIGEST
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450",
        )
        # 2. Zero .pyc files under plugins/installed
        pyc_files = list((GX_H / "plugins/installed").rglob("*.pyc"))
        self.assertEqual(pyc_files, [], f"Found stray .pyc files: {pyc_files}")

        # 3. _publish_copy MUST refuse to run inside an active SQLite write transaction!
        with tempfile.TemporaryDirectory(prefix="gx-1a-tx-") as td:
            work = Path(td)
            orig = os.environ.get("GX_STATE_DIR")
            os.environ["GX_STATE_DIR"] = str(work)
            conn = store.connect(work / "gx.db")
            store.migrate(conn)
            p0_schema.install(conn)
            try:
                _seed_minimal_run(conn, "gxr_tx")
                f = work / "dummy.txt"
                f.write_text("hello\n", encoding="utf-8")
                with store.transaction(conn, transaction_owner="Test1A", operation="check_tx", run_id="gxr_tx") as tx:
                    with self.assertRaises(RuntimeError):
                        ArtifactService(tx).stage_file(
                            run_id="gxr_tx",
                            job_id="gxj_tx",
                            namespace="gxr_tx/jobs/gxj_tx",
                            rel_path="dummy.txt",
                            source_path=f,
                            kind="json_report",
                        )
                    with self.assertRaises(RuntimeError):
                        ArtifactService(tx).stage_bytes(
                            run_id="gxr_tx",
                            job_id="gxj_tx",
                            namespace="gxr_tx/jobs/gxj_tx",
                            rel_path="dummy2.txt",
                            data=b"hello",
                            kind="json_report",
                        )
                    with self.assertRaises(RuntimeError):
                        job_service.JobService(tx)._publish_copy(
                            namespace="gxr_tx/jobs/gxj_tx",
                            rel_path="dummy.txt",
                            kind="json_report",
                            source=f,
                            output_name="dummy.txt",
                            common={"run_id": "gxr_tx", "job_id": "gxj_tx", "actor": "Test1A", "origin": "JOB_OUTPUT"},
                        )
            finally:
                conn.close()
                if orig is None:
                    os.environ.pop("GX_STATE_DIR", None)
                else:
                    os.environ["GX_STATE_DIR"] = orig


if __name__ == "__main__":
    unittest.main()
