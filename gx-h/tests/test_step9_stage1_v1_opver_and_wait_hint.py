"""Step 9 Stage 1 acceptance suite:
  1. v1 `eff_operator_version` strict content-independence under parameterized `lib_sha`
  2. Frozen `@2.0.0` semantic/verdict/eligibility/geometry invariance (separately tracking `verifier_library_sha256`)
  3. Non-bio `exec_key` 3-state identity (published read valid, new node cache miss, paused prepared attempt refused)
  4. `_explain_wait_refusal` `.subject_ref` hint preserving `v6_graph.py` per-event reasons/refs and frozen schema
  5. Real Run 1 staged NACraft offline replay through frozen `org.gx.bio-verifier@1.0.0` + `OutputVerifier.assess`
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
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
from gx_core.p0 import cli, harness_policy, v6_graph, v6_jobs, v6_native, v6_decisions
from gx_core.persistence import store
from gx_core.plugins import catalog as plugin_catalog, loader as plugin_loader


_RUN1_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/"
    "step8c-bio-rna-aptamer-dual-20261216/state_shared/gx.db"
)
_RUN1_ID = "gxr_01m9ztk45d2efr61x9"
_RUN1_NACRAFT_JOB = "gxj_01m9ztsfn1v891d5tp"
_PROD_REPO = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/repo")

_EXPECTED_V1_OPVER = "org.gx.bio-verifier/1.0.0+gx.bio_entity/1.0.0"
_EXPECTED_V1_PKG_DIGEST = "ae595a7fe3bcdc7f1d0b2a3fb7d9a64396d7238cf69aa7fd6bfea001c634b607"
_EXPECTED_V2_PKG_DIGEST = "5ba25ac6f9f8627b4d348237715987cb2d77d82929eff55420600f2afe6cce42"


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
        """Claude R03 §3 + Codex R02 G2: @2.0.0 verdicts/eligibility/layer1-3 stay invariant while lib_sha tracks edit."""
        v2_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "2.0.0"
        self.assertEqual(plugin_catalog.package_digest(v2_dir), _EXPECTED_V2_PKG_DIGEST)

        schema_path = gx_config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = _extract_run1_nacraft_staged(root) or _write_minimal_rna_atp_fixture(root)
            payload = {
                "verifier_mode": "v2",
                "verifier_id": "org.gx.bio.structure_verifier/2",
                "operator_version": "org.gx.bio-verifier/2.0.0",
                "job_id": _RUN1_NACRAFT_JOB,
                "run_id": _RUN1_ID,
                "capability": "nacraft-aptamer-design@1",
                "staged_files": {k: [str(v[0]), v[1]] for k, v in staged.items()},
                "target_spec": None,
                "evaluation_criteria": None,
                "criteria_sha256": "",
                "reference_structure_path": None,
                "contract_schemas": {"science_io": {"path": str(schema_path)}},
                "pkg_digest_helper": None,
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

            # Cross-check against untouched production d5919452 baseline when present
            prod_py = _PROD_REPO / ".venv" / "bin" / "python"
            if prod_py.is_file() and _PROD_REPO.resolve() != gx_config.HARNESS_ROOT.parent.resolve():
                prod_proc = subprocess.run(
                    [str(prod_py), "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
                    input=json.dumps(payload, ensure_ascii=False),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=True,
                )
                prod_doc = json.loads(prod_proc.stdout)

                def _strip_lib_sha(doc: dict) -> dict:
                    cleaned = json.loads(json.dumps(doc))
                    cleaned.pop("verifier_library_sha256", None)
                    if isinstance(cleaned.get("layer1_frozen_intent"), dict):
                        cleaned["layer1_frozen_intent"].pop("verifier_library_sha256", None)
                    return cleaned

                self.assertEqual(_strip_lib_sha(cand_doc), _strip_lib_sha(prod_doc))
                # G2 honesty check: editing verify_cli.py inside gx_bio_entity MUST update verifier_library_sha256
                self.assertNotEqual(cand_doc["verifier_library_sha256"], prod_doc["verifier_library_sha256"])

    def test_03_nonbio_exec_key_three_states_published_new_and_paused_prepared(self):
        """Codex R02 G3 + Claude R03 §4: non-bio 3-state execution identity under method_dependencies change."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            conn = store.open_store(state_dir / "gx.db")
            try:
                spec = {
                    "project": "step9-stage1-nonbio-exec-key",
                    "objective": "Synthetic non-bio exec_key 3-state identity check",
                    "mode": "goal",
                    "capabilities": ["meter-telemetry-ingest@1"],
                    "budget_profile": "p0",
                    "research_effort": "quick",
                }
                from gx_core.p0 import v6_goal

                snap = v6_goal.start(conn, spec, run_key="nonbio-exec-key", current=None)
                run_id = snap["run_id"]
                arts = ArtifactService(conn)
                in_ref = arts.publish_bytes(
                    namespace=f"runs/{run_id}/inputs",
                    rel_path="sample.json",
                    kind="json_data",
                    data=b'{"site_id":"s1","intervals":[{"ts":"2026-12-16T08:00Z","main_kwh":10,"submeters":{"a":9}}]}\n',
                    media_type="application/json",
                    provenance={"role": "raw_telemetry"},
                    run_id=run_id,
                    actor="test",
                    origin="INGEST",
                ).artifact_ref
                in_sha = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (in_ref,)).fetchone()[0]
                manifest_sha = "1" * 64
                runtime = {"python": "3.11.0", "env": "synthetic"}
                deps_v1 = {"python_pkg:synthetic-lib": "1.0.0", "package_content_sha256:synthetic-lib": "a" * 64}
                deps_v2 = {"python_pkg:synthetic-lib": "1.0.0", "package_content_sha256:synthetic-lib": "b" * 64}

                def _make_identity(deps: dict) -> tuple[dict, str]:
                    ident = {
                        "version": 2,
                        "capability": "meter-telemetry-ingest@1",
                        "provider": "org.gx.meter-energy-audit@1.0.0",
                        "program_sha256": "2" * 64,
                        "required_data_sha256": {},
                        "manifest_sha256": manifest_sha,
                        "roles": [["raw_telemetry", in_sha]],
                        "parameters": {},
                        "runtime": runtime,
                        "method_dependencies": deps,
                    }
                    return ident, ids.sha256_of_obj(ident)

                ident_v1, exec_key_v1 = _make_identity(deps_v1)
                ident_v2, exec_key_v2 = _make_identity(deps_v2)

                # State (b): New node after dependency digest change produces a distinct exec_key (clean cache miss)
                self.assertNotEqual(exec_key_v1, exec_key_v2)

                # Prepare a branch + 2 nodes (one published SUCCEEDED, one paused PENDING prepared under deps_v1)
                node_pub = "node_pub_nonbio"
                node_paused = "node_paused_nonbio"
                branch_id = "branch_nonbio"
                op_pub = "op_pub_1"
                op_paused = "op_paused_1"
                spec_pub = {"op": "add_node", "capability": "meter-telemetry-ingest@1", "inputs": [in_ref], "parameters": {}}
                spec_paused = {"op": "add_node", "capability": "meter-telemetry-ingest@1", "inputs": [in_ref], "parameters": {}}
                req_paused = {
                    "run_id": run_id,
                    "capability_version": "meter-telemetry-ingest@1",
                    "binding": {"v6_node_id": node_paused},
                    "inputs": {"raw_telemetry": in_ref},
                    "parameters": {},
                }
                req_sha = ids.sha256_of_obj(req_paused)
                plan_paused = ids.sha256_of_obj({"run": run_id, "graph": 1, "node": node_paused, "spec": spec_paused})
                job_pub = "gxj_pub_nonbio"
                dec_ref = arts.publish_bytes(
                    namespace=f"runs/{run_id}/decisions",
                    rel_path="decision_1.json",
                    kind="json_data",
                    data=b"{}\n",
                    media_type="application/json",
                    provenance={"role": "decision"},
                    run_id=run_id,
                    actor="test",
                    origin="BACKEND",
                ).artifact_ref
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref) VALUES(?,?,?,?,?,?)",
                        (run_id, 1, "4" * 64, None, "{}", dec_ref),
                    )
                    conn.execute(
                        "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,?,?)",
                        (branch_id, run_id, dec_ref, json.dumps({"branch": branch_id, "budget_limits": {}}), "OPEN"),
                    )
                    conn.execute(
                        "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,status,idempotency_key,"
                        "submit_intent_json,input_manifest_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            job_pub,
                            run_id,
                            "meter-telemetry-ingest",
                            "1",
                            "SUCCEEDED",
                            f"job:{run_id}:{op_pub}",
                            "{}",
                            in_ref,
                            "2026-12-16T00:00:00Z",
                        ),
                    )
                    conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (node_pub, run_id, branch_id, 1, dec_ref, json.dumps(spec_pub), op_pub, "SUCCEEDED", job_pub, None, exec_key_v1),
                    )
                    conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256,reused_from) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (node_pub, run_id, op_pub, "plan_pub", exec_key_v1, json.dumps(ident_v1), "{}", "rsha", None),
                    )
                    conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (node_paused, run_id, branch_id, 1, dec_ref, json.dumps(spec_paused), op_paused, "PENDING", None, None, exec_key_v1),
                    )
                    conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256,reused_from) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (node_paused, run_id, op_paused, plan_paused, exec_key_v1, json.dumps(ident_v1), json.dumps(req_paused), req_sha, None),
                    )

                # State (a): Published result remains valid under confirmed_result_identity (v6_jobs.py:565-601)
                proof = {
                    "job_id": job_pub,
                    "admission": {
                        "run_id": run_id,
                        "owner": {"kind": "graph_node", "node_id": node_pub, "exec_key": exec_key_v1},
                        "capability": {"id": "meter-telemetry-ingest", "version": "1", "sha256": manifest_sha},
                        "execution_provider": "org.gx.meter-energy-audit@1.0.0",
                        "program_sha256": "2" * 64,
                        "inputs": [{"role": "raw_telemetry", "sha256": in_sha, "artifact_ref": in_ref}],
                        "input_manifest": {"sha256": "3" * 64, "artifact_ref": in_ref},
                        "parameters": {},
                        "runtime": runtime,
                    },
                    "completion": {"status": "SUCCEEDED"},
                }
                confirmed = v6_jobs.confirmed_result_identity(conn, node_pub, proof, verify_inputs=False)
                self.assertEqual(confirmed["exec_key"], exec_key_v1)

                # State (c): Paused/mid-flight prepared attempt whose method_dependencies changed is honestly refused
                with self.assertRaises(SchemaInvalid) as cm:
                    v6_jobs.fence_admission(
                        conn,
                        req_paused,
                        req_sha,
                        f"job:{run_id}:{op_paused}",
                        "gxj_paused_retry",
                        amounts={},
                        runtime=runtime,
                        method_dependencies=deps_v2,
                        required_data={},
                        provider="org.gx.meter-energy-audit@1.0.0",
                        program_sha256="2" * 64,
                    )
                self.assertIn("Method dependencies changed after the graph node was prepared", str(cm.exception))
            finally:
                conn.close()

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
