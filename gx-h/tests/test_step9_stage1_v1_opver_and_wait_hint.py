"""Step 9 Stage 1 acceptance suite:
  1. v1 `eff_operator_version` strict content-independence under parameterized `lib_sha`
  2. Frozen `@2.0.0` semantic/verdict/eligibility/geometry invariance (separately tracking `verifier_library_sha256`)
  3. Non-bio `exec_key` 3-state identity (published read valid, new node cache miss, paused prepared attempt refused)
  4. `_explain_wait_refusal` `.subject_ref` hint preserving `v6_graph.py` per-event reasons/refs and frozen schema
  5. Real Run 1 staged NACraft offline replay through frozen `org.gx.bio-verifier@1.0.0` + `OutputVerifier.assess`
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

_GX_H = Path(__file__).resolve().parents[1]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core import config as gx_config
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.jobs import verification as job_verification
from gx_core.jobs.service import JobService
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    cli,
    harness_policy,
    manifest as exec_manifest,
    v6_decisions,
    v6_goal,
    v6_graph,
    v6_jobs,
    v6_native,
)
from gx_core.persistence import store
from gx_core.plugins import author_api, catalog as plugin_catalog, goal as goal_plugins, loader as plugin_loader
from tests.test_v6_decisions import bind_native_fixture, branch, draft


_RUN1_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/"
    "step8c-bio-rna-aptamer-dual-20261216/state_shared/gx.db"
)
_RUN1_ID = "gxr_01m9ztk45d2efr61x9"
_RUN1_NACRAFT_JOB = "gxj_01m9ztsfn1v891d5tp"
_BASELINE_COMMIT = "d5919452fda40ef82427644f85758ac27a02aa9e"

_EXPECTED_V1_OPVER = "org.gx.bio-verifier/1.0.0+gx.bio_entity/1.0.0"
_EXPECTED_V1_PKG_DIGEST = "ae595a7fe3bcdc7f1d0b2a3fb7d9a64396d7238cf69aa7fd6bfea001c634b607"
_EXPECTED_V2_PKG_DIGEST = "5ba25ac6f9f8627b4d348237715987cb2d77d82929eff55420600f2afe6cce42"


def _settle_nodes(conn: sqlite3.Connection, run_id: str, node_ids: list[str]) -> dict[str, dict]:
    jobs_svc = JobService(conn)
    v6_jobs.advance(conn, run_id)
    for _ in range(60):
        v6_jobs.advance(conn, run_id)
        rows = {
            r["node_id"]: dict(r)
            for r in conn.execute(
                "SELECT node_id, status, job_id, result_ref, exec_key FROM v6_nodes WHERE run_id=?",
                (run_id,),
            )
        }
        if all(rows[nid]["status"] in ("SUCCEEDED", "FAILED", "REUSED") for nid in node_ids):
            break
        for nid in node_ids:
            jid = rows[nid].get("job_id")
            if jid and rows[nid]["status"] not in ("SUCCEEDED", "FAILED", "REUSED"):
                jobs_svc.wait(jid, timeout_seconds=15.0)
    v6_jobs.advance(conn, run_id)
    jobs_svc.reconcile(run_id)
    return {
        r["node_id"]: dict(r)
        for r in conn.execute(
            "SELECT node_id, status, job_id, result_ref, exec_key FROM v6_nodes WHERE run_id=?",
            (run_id,),
        )
    }


def _baseline_verify_cli_bytes() -> bytes:
    """Return pinned pre-Stage-1 (`d5919452`) verify_cli.py bytes independent of any mutable prod checkout."""
    repo_root = _GX_H.parent
    rel = "gx-h/gx_libs/gx_bio_entity_pkg/src/gx_bio_entity/verify_cli.py"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{_BASELINE_COMMIT}:{rel}"],
        capture_output=True,
    )
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout
    # Fallback for shallow archives without d5919452: reconstruct the pre-Stage-1 line deterministically.
    cur = (_GX_H / "gx_libs" / "gx_bio_entity_pkg" / "src" / "gx_bio_entity" / "verify_cli.py").read_text(encoding="utf-8")
    old = cur.replace(
        '("org.gx.bio-verifier/2.0.0" if is_v2 else f"org.gx.bio-verifier/1.0.0+{gbe.OPERATOR_VERSION}")',
        '(f"org.gx.bio-verifier/2.0.0" if is_v2 else f"org.gx.bio-verifier/1.0.0+{gbe.OPERATOR_VERSION}+sha256:{lib_sha[:16]}")',
        1,
    )
    if old == cur:
        raise RuntimeError("Could not reconstruct pre-Stage-1 baseline verify_cli.py")
    return old.encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_minimal_rna_atp_fixture(root: Path) -> dict[str, tuple[Path, str]]:
    """Build a self-contained valid RNA (chain A) + ATP ligand (chain B) CIF + gx.candidate_cohort/4."""
    cif_text = """data_rna_atp
_entry.id rna_atp
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_entity_id
_atom_site.label_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.B_iso_or_equiv
_atom_site.auth_seq_id
_atom_site.auth_comp_id
_atom_site.auth_asym_id
_atom_site.auth_atom_id
_atom_site.pdbx_PDB_model_num
ATOM 1 P P . G A 1 1 ? 0.000 0.000 0.000 1.00 20.00 1 G A P 1
ATOM 2 C4' C4' . G A 1 1 ? 1.500 0.000 0.000 1.00 20.00 1 G A C4' 1
ATOM 3 P P . C A 1 2 ? 5.000 0.000 0.000 1.00 20.00 2 C A P 1
ATOM 4 C4' C4' . C A 1 2 ? 6.500 0.000 0.000 1.00 20.00 2 C A C4' 1
HETATM 5 PA P . ATP B 2 . ? 12.000 0.000 0.000 1.00 20.00 1 ATP B PA 1
HETATM 6 O1A O . ATP B 2 . ? 13.400 0.000 0.000 1.00 20.00 1 ATP B O1A 1
"""
    cif_path = root / "structures" / "design_0.cif"
    cif_path.parent.mkdir(parents=True, exist_ok=True)
    cif_bytes = cif_text.encode("utf-8")
    cif_path.write_bytes(cif_bytes)
    cif_sha = _sha256_bytes(cif_bytes)

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": "synthetic-rna-atp-stage1",
        "target_id": "synthetic-atp",
        "eval_role": "generation",
        "chain_mapping": {
            "binder_chain": "A",
            "receptor_chains": ["B"],
            "target_chain_map": {"B": "B"},
            "target_subchain_map": {"B": "B"},
        },
        "produced_by": {
            "capability": "nacraft-aptamer-design@1",
            "env_id": "gx-nacraft",
            "model_identity": {"model": "nacraft", "architecture_family": "boltz1", "stage_role": "generation"},
        },
        "conditioning_applied": {"mode": "de_novo", "polymer_type": "rna"},
        "candidates": [
            {
                "candidate_id": "design_0",
                "member_id": "design_0",
                "evaluation_id": "design_0",
                "sequence": "GC",
                "chemistry": "linear",
                "structure": {
                    "path": "structures/design_0.cif",
                    "sha256": cif_sha,
                    "format": "mmcif",
                },
            }
        ],
    }
    coh_path = root / "candidate-cohort.json"
    coh_bytes = json.dumps(cohort, indent=2, sort_keys=True).encode("utf-8")
    coh_path.write_bytes(coh_bytes)
    coh_sha = _sha256_bytes(coh_bytes)
    return {
        "candidate-cohort.json": (coh_path, coh_sha),
        "structures/design_0.cif": (cif_path, cif_sha),
    }


def _extract_run1_nacraft_staged(root: Path) -> dict[str, tuple[Path, str]] | None:
    if not _RUN1_DB.is_file():
        return None
    conn = sqlite3.connect(f"file:{_RUN1_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        arts = ArtifactService(conn)
        rows = conn.execute(
            "SELECT artifact_ref, sha256, provenance_json FROM artifacts "
            "WHERE run_id=? AND provenance_json LIKE ? ORDER BY rowid",
            (_RUN1_ID, f"%{_RUN1_NACRAFT_JOB}%"),
        ).fetchall()
        if not rows:
            return None
        staged: dict[str, tuple[Path, str]] = {}
        for a in rows:
            prov = json.loads(a["provenance_json"] or "{}")
            name = prov.get("name") or prov.get("output_name") or prov.get("rel_path")
            if not name or name in ("stdout", "stderr"):
                continue
            dst = root / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            data = arts.read_bytes(a["artifact_ref"])
            dst.write_bytes(data)
            staged[str(name)] = (dst, str(a["sha256"]))
        return staged if "candidate-cohort.json" in staged else None
    finally:
        conn.close()


class TestStep9Stage1V1OpverAndWaitHint(unittest.TestCase):
    def test_01_v1_operator_version_strictly_content_independent(self):
        """Claude R02 §4(2): parameterize arbitrary lib_sha values and verify v1 operator_version never drifts."""
        import gx_bio_entity.verify_cli as vc

        lib_shas = [
            "0" * 64,
            "a" * 64,
            "f" * 64,
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = _write_minimal_rna_atp_fixture(root)
            for fake_sha in lib_shas:
                with patch.object(vc, "_compute_library_digest", return_value=(fake_sha, "test-spec/1")):
                    # 1) Missing-cohort path
                    r_empty = vc.verify_staged_job(
                        job_id="gxj_empty",
                        run_id="gxr_test",
                        capability="nacraft-aptamer-design@1",
                        staged_files={},
                        verifier_mode="v1",
                        operator_version=None,
                    )
                    self.assertEqual(r_empty["operator_version"], _EXPECTED_V1_OPVER)
                    self.assertEqual(r_empty["verifier_library_sha256"], fake_sha)
                    self.assertEqual(r_empty["layer1_frozen_intent"]["verifier_library_sha256"], fake_sha)

                    # 2) Valid-cohort path
                    r_ok = vc.verify_staged_job(
                        job_id="gxj_ok",
                        run_id="gxr_test",
                        capability="nacraft-aptamer-design@1",
                        staged_files=staged,
                        verifier_mode="v1",
                        operator_version=None,
                    )
                    self.assertEqual(r_ok["operator_version"], _EXPECTED_V1_OPVER)
                    self.assertEqual(r_ok["overall_scientific_verdict"], "VERIFIED")
                    self.assertEqual(r_ok["verifier_library_sha256"], fake_sha)
                    self.assertEqual(r_ok["layer1_frozen_intent"]["verifier_library_sha256"], fake_sha)

        # Verify frozen org.gx.bio-verifier@1.0.0 package digest is untouched
        v1_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "1.0.0"
        self.assertEqual(plugin_catalog.package_digest(v1_dir), _EXPECTED_V1_PKG_DIGEST)

    def test_02_v2_semantic_verdict_eligibility_geometry_invariance_and_frozen_digests(self):
        """Claude R03 §3 + Codex R02 G2: @2.0.0 verdicts/eligibility/layer1-3 stay invariant vs pinned d5919452 while lib_sha tracks edit."""
        v2_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "2.0.0"
        self.assertEqual(plugin_catalog.package_digest(v2_dir), _EXPECTED_V2_PKG_DIGEST)

        schema_path = gx_config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
        pkg_digest_path = gx_config.HARNESS_ROOT / "gx_core" / "capabilities" / "pkg_digest.py"
        pkg_digest_helper = {
            "module_path": str(pkg_digest_path),
            "sha256": _sha256_bytes(pkg_digest_path.read_bytes()),
        }
        src_pkg = _GX_H / "gx_libs" / "gx_bio_entity_pkg" / "src" / "gx_bio_entity"

        def _strip_lib_sha(doc: dict) -> dict:
            cleaned = json.loads(json.dumps(doc))
            cleaned.pop("verifier_library_sha256", None)
            if isinstance(cleaned.get("layer1_frozen_intent"), dict):
                cleaned["layer1_frozen_intent"].pop("verifier_library_sha256", None)
            return cleaned

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Build an isolated copy of gx_bio_entity pinned to pre-Stage-1 d5919452 verify_cli.py
            # so this comparison ALWAYS runs and never depends on mutable external checkouts.
            baseline_src = root / "baseline_src"
            shutil.copytree(
                src_pkg,
                baseline_src / "gx_bio_entity",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            (baseline_src / "gx_bio_entity" / "verify_cli.py").write_bytes(_baseline_verify_cli_bytes())

            cases: list[tuple[str, dict[str, tuple[Path, str]]]] = [
                ("synthetic_rna_atp", _write_minimal_rna_atp_fixture(root / "synthetic")),
            ]
            run1_staged = _extract_run1_nacraft_staged(root / "run1")
            if run1_staged:
                cases.append(("run1_real_nacraft", run1_staged))

            for label, staged in cases:
                with self.subTest(case=label):
                    payload = {
                        "verifier_mode": "v2",
                        "verifier_id": "org.gx.bio.structure_verifier/2",
                        "operator_version": "org.gx.bio-verifier/2.0.0",
                        "job_id": _RUN1_NACRAFT_JOB if label == "run1_real_nacraft" else "gxj_synthetic",
                        "run_id": _RUN1_ID if label == "run1_real_nacraft" else "gxr_synthetic",
                        "capability": "nacraft-aptamer-design@1",
                        "staged_files": {k: [str(v[0]), v[1]] for k, v in staged.items()},
                        "target_spec": None,
                        "evaluation_criteria": None,
                        "criteria_sha256": "",
                        "reference_structure_path": None,
                        "contract_schemas": {"science_io": {"path": str(schema_path)}},
                        "pkg_digest_helper": pkg_digest_helper,
                    }
                    cand_proc = subprocess.run(
                        [sys.executable, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
                        input=json.dumps(payload, ensure_ascii=False),
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=True,
                    )
                    cand_doc = json.loads(cand_proc.stdout)
                    self.assertEqual(cand_doc["operator_version"], "org.gx.bio-verifier/2.0.0")
                    self.assertEqual(cand_doc["overall_scientific_verdict"], "VERIFIED")
                    self.assertTrue(cand_doc["schema_validation"]["valid"])

                    base_env = {**os.environ, "PYTHONPATH": str(baseline_src), "PYTHONDONTWRITEBYTECODE": "1"}
                    base_proc = subprocess.run(
                        [sys.executable, "-B", "-m", "gx_bio_entity.verify_cli"],
                        input=json.dumps(payload, ensure_ascii=False),
                        capture_output=True,
                        text=True,
                        env=base_env,
                        timeout=60,
                        check=True,
                    )
                    base_doc = json.loads(base_proc.stdout)
                    self.assertEqual(_strip_lib_sha(cand_doc), _strip_lib_sha(base_doc))
                    # G2 honesty check: editing verify_cli.py inside gx_bio_entity MUST update verifier_library_sha256
                    self.assertNotEqual(cand_doc["verifier_library_sha256"], base_doc["verifier_library_sha256"])

    def test_03_nonbio_exec_key_three_states_published_new_and_paused_prepared(self):
        """Codex R02 G3 + R01 blind-review fix + Claude R03 §4:
        Real non-bio (`meter-telemetry-ingest@1`) compilation, scheduling, reuse, miss, and paused-attempt refusal
        through unmocked `v6_jobs._compile`, `v6_jobs.v6_method_context.dependencies`, `v6_jobs.advance`, and `JobService`.
        """
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(stage))

        raw_a = stage / "raw_a.json"
        raw_a.write_text(
            json.dumps({
                "site_id": "site_g3_a",
                "intervals": [
                    {"ts": "2026-12-16T08:00Z", "main_kwh": 100.0, "submeters": {"hvac": 40.0, "it": 55.0}},
                ],
                "reported_loss_kwh": 5.0,
            }),
            encoding="utf-8",
        )
        raw_b = stage / "raw_b.json"
        raw_b.write_text(
            json.dumps({
                "site_id": "site_g3_b",
                "intervals": [
                    {"ts": "2026-12-16T09:00Z", "main_kwh": 200.0, "submeters": {"hvac": 90.0, "it": 100.0}},
                ],
                "reported_loss_kwh": 10.0,
            }),
            encoding="utf-8",
        )

        from gx_core.capabilities import input_domain as cap_input_domain

        dep_digest = ["a" * 64]
        orig_goal_method = goal_plugins.method
        orig_declarations = cap_input_domain.declarations

        def _dep_hook(capability: str, executable: str | None, probe):
            return {"synthetic_dep_sha256": dep_digest[0]}

        def _wrapped_goal_method(conn, run_id, capability, *, historical=False, module_binding=None):
            if capability == "meter-telemetry-ingest@1":
                return author_api.GoalMethod(dependencies=_dep_hook)
            return orig_goal_method(conn, run_id, capability, historical=historical, module_binding=module_binding)

        def _wrapped_declarations(card_ad, manifest_ad):
            decls = orig_declarations(card_ad, manifest_ad)
            if not decls and isinstance(manifest_ad, dict) and "gx.method_contract/1" in manifest_ad:
                return {"telemetry_deterministic": {"inputs": {}, "randomness": {"mode": "deterministic"}}}
            return decls

        conn = self.enterContext(closing(store.open_store(stage / "gx.db")))
        with (
            patch.object(goal_plugins, "method", side_effect=_wrapped_goal_method),
            patch.object(cap_input_domain, "declarations", side_effect=_wrapped_declarations),
        ):
            run_id = v6_goal.start(
                conn,
                {
                    "mode": "goal",
                    "harness_policy": harness_policy.VERSION,
                    "discovery_policy": capability_views.DISCOVERY_POLICY,
                    "project": "step9-stage1-nonbio-exec-key",
                    "research_effort": "quick",
                    "objective": "Verify real 3-state execution identity on non-bio meter telemetry ingest.",
                    "capabilities": ["meter-telemetry-ingest@1"],
                    "input_files": [
                        {"role": "raw_a", "path": str(raw_a)},
                        {"role": "raw_b", "path": str(raw_b)},
                    ],
                },
                run_key="nonbio-exec-key-real",
                current=None,
            )["run_id"]
            inputs_env = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
            ref_by_role = {f["role"]: f["artifact_ref"] for f in inputs_env["files"]}
            ref_a = ref_by_role["raw_a"]
            ref_b = ref_by_role["raw_b"]

            # 1) Original published execution under dep_digest = "a"*64
            dec1 = draft(
                {**branch(), "budget_limits": {"job_submissions": 6, "cpu_seconds": 180}},
                {
                    "op": "add_node",
                    "node": "local:ingest-orig",
                    "branch": "local:sample",
                    "capability": "meter-telemetry-ingest@1",
                    "inputs": [{"role": "raw_telemetry", "ref": ref_a}],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Normalize raw_a under dependency digest v1",
                },
            )
            adopted1 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=dec1)
            branch_id = adopted1["aliases"]["local:sample"]
            nid_orig = adopted1["aliases"]["local:ingest-orig"]
            settled1 = _settle_nodes(conn, run_id, [nid_orig])
            orig = settled1[nid_orig]
            self.assertEqual(orig["status"], "SUCCEEDED", orig)
            self.assertIsNotNone(orig["job_id"])
            self.assertIsNotNone(orig["result_ref"])
            self.assertTrue(ArtifactService(conn).verify(orig["result_ref"])["ok"])
            att_orig = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (nid_orig,)).fetchone()
            self.assertEqual(json.loads(att_orig["identity_json"])["method_dependencies"], {"synthetic_dep_sha256": "a" * 64})
            self.assertIsNone(att_orig["reused_from"])

            # 2) Positive reuse control: same input & same dep_digest ("a"*64) MUST reuse orig via real compile + advance
            self.assertIsNotNone(v6_goal.ensure_task(conn, run_id))
            dec2 = draft(
                {
                    "op": "add_node",
                    "node": "local:ingest-same-dep",
                    "branch": branch_id,
                    "capability": "meter-telemetry-ingest@1",
                    "inputs": [{"role": "raw_telemetry", "ref": ref_a}],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Confirm identical dependency digest hits real reuse",
                },
            )
            adopted2 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=dec2)
            nid_same = adopted2["aliases"]["local:ingest-same-dep"]
            settled2 = _settle_nodes(conn, run_id, [nid_same])
            same = settled2[nid_same]
            att_same = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (nid_same,)).fetchone()
            self.assertEqual(same["status"], "REUSED", same)
            self.assertEqual(same["exec_key"], orig["exec_key"])
            self.assertEqual(att_same["reused_from"], nid_orig)
            self.assertEqual(same["job_id"], orig["job_id"])
            self.assertEqual(same["result_ref"], orig["result_ref"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,)).fetchone()[0], 1)

            # 3) Change ONLY method_dependencies digest ("a"*64 -> "b"*64)
            dep_digest[0] = "b" * 64

            # State (a): Published result remains valid under real confirmed_result_identity (verify_inputs=True)
            proof_orig = exec_manifest.read_manifest(conn, orig["job_id"])
            confirmed = v6_jobs.confirmed_result_identity(conn, nid_orig, proof_orig, verify_inputs=True)
            self.assertEqual(confirmed["exec_key"], orig["exec_key"])
            self.assertTrue(ArtifactService(conn).verify(orig["result_ref"])["ok"])

            # State (b): New node with same input under changed dep_digest MUST miss reuse and execute independently
            self.assertIsNotNone(v6_goal.ensure_task(conn, run_id))
            dec3 = draft(
                {
                    "op": "add_node",
                    "node": "local:ingest-new-dep",
                    "branch": branch_id,
                    "capability": "meter-telemetry-ingest@1",
                    "inputs": [{"role": "raw_telemetry", "ref": ref_a}],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Verify changed dependency digest misses reuse and runs independently",
                },
            )
            adopted3 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=dec3)
            nid_new = adopted3["aliases"]["local:ingest-new-dep"]
            settled3 = _settle_nodes(conn, run_id, [nid_new])
            new_row = settled3[nid_new]
            att_new = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (nid_new,)).fetchone()
            self.assertEqual(json.loads(att_new["identity_json"])["method_dependencies"], {"synthetic_dep_sha256": "b" * 64})
            self.assertNotEqual(new_row["exec_key"], orig["exec_key"])
            self.assertEqual(new_row["status"], "SUCCEEDED", new_row)
            self.assertIsNone(att_new["reused_from"])
            self.assertIsNotNone(new_row["job_id"])
            self.assertIsNotNone(new_row["result_ref"])
            self.assertNotEqual(new_row["job_id"], orig["job_id"])
            self.assertNotEqual(new_row["result_ref"], orig["result_ref"])
            self.assertTrue(ArtifactService(conn).verify(new_row["result_ref"])["ok"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,)).fetchone()[0], 2)

            # State (c): Paused/prepared PENDING attempt compiled under "b"*64 is honestly refused if dep_digest flips to "c"*64
            self.assertIsNotNone(v6_goal.ensure_task(conn, run_id))
            dec4 = draft(
                {
                    "op": "add_node",
                    "node": "local:ingest-paused",
                    "branch": branch_id,
                    "capability": "meter-telemetry-ingest@1",
                    "inputs": [{"role": "raw_telemetry", "ref": ref_b}],
                    "parameters": {},
                    "depends_on": [],
                    "question": "Prepared attempt before dependency drift",
                },
            )
            adopted4 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=dec4)
            nid_paused = adopted4["aliases"]["local:ingest-paused"]
            node_paused = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (nid_paused,)).fetchone()
            graph_inputs: list = []
            refs_paused = v6_jobs._dependencies(
                conn, node_paused, json.loads(node_paused["spec_json"]), check_all=True, graph_inputs=graph_inputs
            )
            v6_jobs._compile(conn, node_paused, refs_paused, graph_inputs=graph_inputs)
            att_paused = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (nid_paused,)).fetchone()
            self.assertEqual(json.loads(att_paused["identity_json"])["method_dependencies"], {"synthetic_dep_sha256": "b" * 64})

            dep_digest[0] = "c" * 64
            req_paused = json.loads(att_paused["request_json"])
            with self.assertRaises(SchemaInvalid) as cm:
                JobService(conn).submit(
                    **req_paused,
                    idempotency_key=node_paused["operation_key"],
                )
            self.assertIn("Method dependencies changed after the graph node was prepared", str(cm.exception))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,)).fetchone()[0], 2)

    def test_04_explain_wait_refusal_subject_ref_preserves_graph_details_and_contract(self):
        """Codex R02 §F + Claude R02 §3: .subject_ref gets default-wake hint while preserving v6_graph reasons/refs."""
        run_packet = {"harness_policy": harness_policy.VERSION, "scope": "run"}
        mod_packet = {"harness_policy": harness_policy.VERSION, "scope": "module:mod_1"}

        # 1) Run scope: reconsider_when[0].subject_ref with invalid_watch_subject
        err_subj = SchemaInvalid(
            "Watch subject is outside the current graph and visible evidence: gxj_123. Omit reconsider_when to use default wakes.",
            details={
                "field": "reconsider_when[0].subject_ref",
                "reason": "invalid_watch_subject",
                "valid_subject_refs": ["node_abc", "run"],
            },
        )
        with patch.object(v6_native, "brief", return_value=run_packet):
            v6_native._explain_wait_refusal({}, {}, err_subj)
        self.assertIn("Omit reconsider_when for default wakes", err_subj.message)
        self.assertIn("subject_ref", err_subj.message)
        self.assertEqual(err_subj.details["reason"], "invalid_watch_subject")
        self.assertEqual(err_subj.details["valid_subject_refs"], ["node_abc", "run"])

        # 2) Run scope: watch_subject_ambiguous preserves reason and options verbatim
        err_ambig = SchemaInvalid(
            "Choose the submitted node whose Job should wake this decision",
            details={
                "field": "reconsider_when[0].subject_ref",
                "reason": "watch_subject_ambiguous",
                "options": ["local:a", "local:b"],
            },
        )
        with patch.object(v6_native, "brief", return_value=run_packet):
            v6_native._explain_wait_refusal({}, {}, err_ambig)
        self.assertEqual(err_ambig.details["reason"], "watch_subject_ambiguous")
        self.assertEqual(err_ambig.details["options"], ["local:a", "local:b"])
        self.assertIn("Omit reconsider_when for default wakes", err_ambig.message)

        # 3) Run scope: reconsider_when[0].event continues to work identically
        err_ev = SchemaInvalid("Bad watch event", details={"field": "reconsider_when[0].event"})
        with patch.object(v6_native, "brief", return_value=run_packet):
            v6_native._explain_wait_refusal({}, {}, err_ev)
        self.assertIn("allowed_events", err_ev.details)
        self.assertIn("Omit reconsider_when for default wakes", err_ev.message)

        # 4) Module scope remains untouched (no scope bypass)
        err_mod = SchemaInvalid(
            "Watch subject is outside the current graph and visible evidence: gxj_123.",
            details={"field": "reconsider_when[0].subject_ref", "reason": "invalid_watch_subject"},
        )
        orig_msg = err_mod.message
        with patch.object(v6_native, "brief", return_value=mod_packet):
            v6_native._explain_wait_refusal({}, {}, err_mod)
        self.assertEqual(err_mod.message, orig_msg)

        # 5) All 3 core contracts remain byte-identical
        self.assertEqual(
            _sha256_bytes((gx_config.HARNESS_ROOT / "contracts" / "mcp_tools.json").read_bytes()),
            "a0509e2705914b322c13f3ea8a0abed74a48dd979dbda51eadb08961f9c04fb8",
        )
        self.assertEqual(
            _sha256_bytes((gx_config.HARNESS_ROOT / "contracts" / "v6_revision.schema.json").read_bytes()),
            "08f99bc574ed3f7addd6ff660f137df7b8c0bac15edc662d570021f40505dba4",
        )
        self.assertEqual(
            _sha256_bytes((gx_config.HARNESS_ROOT / "contracts" / "db_schema.sql").read_bytes()),
            "303e1ccd6438d045b280254647157aabb212e800fa4dca3c532acf20335ddd97",
        )

    def test_05_run1_real_staged_nacraft_offline_replay_under_v1_verifier(self):
        """End-to-end offline replay of Run 1's actual staged NACraft files through frozen org.gx.bio-verifier@1.0.0."""
        reg = plugin_loader.bootstrap(selected=[("org.gx.bio-verifier", "1.0.0")])
        self.assertEqual(dict(reg.failures), {})
        v1_plugin = next(iter(reg.plugins.values()))
        entry = v1_plugin.contributions.verifiers["org.gx.bio.structure_verifier/1"]
        self.assertEqual(entry.operator_version, _EXPECTED_V1_OPVER)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = _extract_run1_nacraft_staged(root)
            used_real_run1 = staged is not None
            if staged is None:
                staged = _write_minimal_rna_atp_fixture(root)

            # Call the exact frozen org.gx.bio-verifier@1.0.0 evaluator through GX OutputVerifier.assess()
            # (the exact code path that raised ValueError: verification receipt does not match operator_version in Run 1!)
            verifier = job_verification.OutputVerifier(
                operator_version=entry.operator_version,
                verifier_id="org.gx.bio.structure_verifier/1",
                verifier_digest=_EXPECTED_V1_PKG_DIGEST,
                evaluate=lambda **kw: entry.evaluate(
                    job_id=kw["job_id"],
                    run_id=kw["run_id"],
                    capability=kw["capability"],
                    staged_files=kw["staged_files"],
                    admission=kw.get("admission"),
                    manifest_doc=kw.get("manifest_doc"),
                    ctx=None,
                ),
            )
            receipt = verifier.assess(
                conn=None,
                run_id=_RUN1_ID,
                job_id=_RUN1_NACRAFT_JOB,
                capability="nacraft-aptamer-design@1",
                admission=None,
                manifest_doc=None,
                raw_outputs={},
                documents_out={},
                staged_files=staged,
                staged_docs={},
                bound_outputs={},
            )
            doc = receipt.document
            self.assertEqual(doc["operator_version"], entry.operator_version)
            self.assertEqual(doc["overall_scientific_verdict"], "VERIFIED")
            self.assertTrue(doc["schema_validation"]["valid"])
            self.assertFalse(doc.get("evaluation_error"))
            elig = doc["consumption_eligibility"]
            self.assertTrue(all(r["eligibility_status"] == "ELIGIBLE" for r in elig))
            if used_real_run1:
                self.assertEqual(len(elig), 2)
                self.assertEqual(elig[0]["member_entity_sha256"], elig[1]["member_entity_sha256"])


if __name__ == "__main__":
    unittest.main()
