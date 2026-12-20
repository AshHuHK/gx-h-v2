"""Phase 5.0 + 5A comprehensive acceptance test suite for the unified biological science layer.

Covers ALL converged architectural contracts from Codex (G-257/G-259/G-260) and Claude (G-258/G-261):
  1. Codex A4 Suite 1: compact `gx.pkg_digest/1` probe (60-file editable package < 500B stdout,
     truncation & empty fail-closed), real `X -> Y -> X` runtime dependency conflict invalidating
     in-flight subscriber `REUSED`, cache hit, and reservation (while keeping original outputs and
     leaving missing/incomparable observations unblocked).
  2. Codex A4 Suite 1 + Claude G-261: method-scoped duplicate `verifier_id` preflight fails loud
     before launch for method M declaring conflicting ID, while sibling method N in the SAME
     package P succeeds cleanly, and unrelated catalog plugins never pollute a method's closure.
  3. Codex A4 Suite 2 + Claude G-261: `org.gx.bio-verifier@2.0.0` via real `OutputVerifier.assess`
     + read-only `MethodContext(writable=False)` + single-owner official `science_io.schema.json`
     (full root Draft202012Validator, fail-closed SHA-256 check, rejects `/3` & extra keys) +
     monotonic cross-generation refutation (v1 refuted member re-published as ELIGIBLE under v2
     is STILL blocked by `(member_id, structure_sha256)`).
  4. Real biological controls (`4DJS`, `7BOB`, `6RLV`, `6BEN`) + negative controls (D->L proxy
     substitution against reference structure, chiral inversion mirror, non-head-to-tail never
     falling back to C_last-N_first, multi-model ensemble without representative -> UNASSESSED,
     externalized criteria thresholds, Duval stereochemistry preservation).
  5. Multi-backend unified handoff (`af3`, `protenix`, `boltz2`, `af2`): linear golden byte-parity
     with Step 4B, cyclic + D-AA AF3 `gemmi.cif` `userCCD` + `bondedAtomPairs`, Protenix
     `covalent_bonds` + `modifications`, Boltz-2 `cyclic`/`constraints`/entity-merge guard,
     stock AF2 explicit `skip_reason` on D-AA (never silent proxy), and proper Kabsch RMSD.
  6. Static architectural gates: frozen `gx_struct_math` 0 bytes changed, zero domain names in
     Step 5 `gx_core/` modules, zero duplicate schema in `org.gx.bio-verifier@2.0.0`, zero
     hardcoded `D_AA3` table in `gx_bio_entity`.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import venv as _venv
from pathlib import Path
from unittest import mock

import gemmi
import numpy as np

import gx_bio_entity as gbe
from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, pkg_digest, registry, shipped
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.governance import assets
from gx_core.context import Ctx, Principal
from gx_core.jobs import verification as job_verification
from gx_core.jobs.service import JobService
from gx_core.p0 import consumption_gate, manifest as execution_manifest, v6_jobs
from gx_core.plugins import goal as goal_plugins, loader as plugin_loader
from gx_core.plugins.catalog import Catalog, Pin, package_digest
from acceptance.harness_refactor.modules.research_study import ResearchStudy

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
FIXTURES_DIR = HARNESS_ROOT / "tests" / "fixtures" / "phase1_portable"
CCD_MIRROR_DIR = HARNESS_ROOT / "var" / "science-data" / "ccd-mirror"
BIO_VERIFIER_V2_DIR = HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "2.0.0"
SCI_SCHEMA_PATH = HARNESS_ROOT / "contracts" / "science_io.schema.json"
EXPECTED_SCI_SCHEMA_SHA = "69d3d96a965e4c63e434914b36ce802b5dc2f27e54b2ffc23ba6f6404d4965b3"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_minimal_cyclic_cif(
    path: Path,
    *,
    models: list[tuple[int, float]],
    representative_id: str | None = None,
) -> None:
    """Write a minimal valid 4-residue protein mmCIF with controlled C_last - N_first distances."""
    lines = ["data_test_ensemble", "#"]
    if representative_id is not None:
        lines.append(f"_pdbx_nmr_representative.conformer_id {representative_id}")
        lines.append("#")
    lines.extend([
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_asym_id",
        "_atom_site.pdbx_PDB_model_num",
    ])
    aid = 0
    for mnum, c_n_dist in models:
        # 4 GLY residues arranged so residue 4 C is at (c_n_dist, 0, 0) from residue 1 N at (0, 0, 0)
        # with reasonable CA-C-N / C-N-CA angles (~116 deg).
        res_coords = [
            # (seq, [(atom, elem, x, y, z), ...])
            (1, [("N", "N", 0.0, 0.0, 0.0), ("CA", "C", -0.7, 1.25, 0.0), ("C", "C", -2.2, 1.25, 0.0), ("O", "O", -2.8, 2.3, 0.0)]),
            (2, [("N", "N", -2.8, 0.1, 0.0), ("CA", "C", -2.8, -1.35, 0.0), ("C", "C", -1.4, -1.9, 0.0), ("O", "O", -1.2, -3.1, 0.0)]),
            (3, [("N", "N", -0.4, -1.0, 0.0), ("CA", "C", 1.0, -1.4, 0.0), ("C", "C", 2.0, -0.3, 0.0), ("O", "O", 3.1, -0.5, 0.0)]),
            (4, [("N", "N", 2.0, 1.0, 0.0), ("CA", "C", c_n_dist + 0.7, 1.25, 0.0), ("C", "C", c_n_dist, 0.0, 0.0), ("O", "O", c_n_dist + 0.6, -1.05, 0.0)]),
        ]
        for seq, atoms in res_coords:
            for aname, elem, x, y, z in atoms:
                aid += 1
                lines.append(
                    f"ATOM {aid} {elem} {aname} . GLY A 1 {seq} {x:.3f} {y:.3f} {z:.3f} 1.00 20.00 {seq} A {mnum}"
                )
    lines.append("#")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_valid_cohort_v4(
    *,
    job_id: str,
    capability: str,
    cif_path: Path,
    cif_rel: str,
    member_id: str,
    sequence: str,
    polymer_type: str = "protein",
    binder_chain: str = "A",
    receptor_chains: list[str] | None = None,
    comp_ids: list[str] | None = None,
) -> dict:
    sha = _sha256_file(cif_path)
    chem: dict = {"confirmed": True, "polymer_type": polymer_type}
    if comp_ids:
        chem["comp_ids"] = list(comp_ids)
    return gbe.build_cohort_v4(
        job_id=job_id,
        capability=capability,
        stage="evaluation",
        architecture_family="boltz2",
        stage_role="evaluation",
        candidates=[
            {
                "candidate_id": member_id,
                "sequence": sequence,
                "polymer_type": polymer_type,
                "rank": 1,
                "states": [
                    {
                        "state_index": 0,
                        "evaluation_id": f"{member_id}:s0",
                        "member_id": member_id,
                        "files": [{"format": "cif", "path": cif_rel, "sha256": sha}],
                        "scores": [{"metric": "iptm", "value": 0.85, "unit": "probability", "scope": {"self_assessment": False}}],
                        "raw_measurements": {"iptm": 0.85},
                        "chain_mapping": {
                            "binder_chain": binder_chain,
                            "receptor_chains": list(receptor_chains or ()),
                        },
                        "chemical_identity": chem,
                    }
                ],
            }
        ],
    )


class Step5UnifiedBioLayerTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Codex A4 Suite 1: compact gx.pkg_digest/1 + truncation + X->Y->X runtime conflict
    # ------------------------------------------------------------------
    def test_01_codex_a4_suite1_compact_pkg_digest_and_xyx_runtime_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            vdir = work / "venv"
            _venv.EnvBuilder(with_pip=False, symlinks=True).create(vdir)
            vpy = vdir / "bin" / "python"
            site = next((vdir / "lib").glob("python*/site-packages"))
            src_root = work / "src"
            pkg = src_root / "gx_bigpkg"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text("VAL = 'X'\n", encoding="utf-8")
            # 60 source files (old dist_files format would exceed 4,000-char stdout cap!)
            for i in range(60):
                (pkg / f"submod_long_name_{i:03d}.py").write_text(f"K = {i}\n", encoding="utf-8")
            (site / "gx_bigpkg.pth").write_text(str(src_root) + "\n", encoding="utf-8")
            dinfo = site / "gx_bigpkg-1.0.0.dist-info"
            dinfo.mkdir()
            (dinfo / "METADATA").write_text("Metadata-Version: 2.1\nName: gx-bigpkg\nVersion: 1.0.0\n", encoding="utf-8")
            (dinfo / "RECORD").write_text("gx_bigpkg.pth,,\ngx_bigpkg-1.0.0.dist-info/METADATA,,\n", encoding="utf-8")

            env_spec = {
                "env_id": "ut-bigpkg",
                "kind": "VENV",
                "python_executable": str(vpy),
                "requirements": {"gx-bigpkg": "==1.0.0"},
            }
            p_big = environments.probe(env_spec, content_digest_packages=["gx-bigpkg"])
            self.assertEqual(p_big["status"], "HEALTHY")
            self.assertEqual(p_big["package_content_digest_spec"], pkg_digest.DIGEST_SPEC)
            sha_x = p_big["package_content_sha256"]["gx-bigpkg"]
            self.assertIsNotNone(sha_x)
            self.assertEqual(len(sha_x), 64)
            # Stdout stayed compact (< 500 chars despite 61 files!)
            self.assertLess(len(p_big["interpreter"]["run"]["stdout"]), 500)

            # Empty file pairs -> fail closed (None)
            self.assertIsNone(pkg_digest.hash_file_pairs([]))

            # Truncated stdout (>= 4000 chars) -> fail closed (NOT HEALTHY, digest None)
            with mock.patch("gx_core.capabilities.environments.procs.run_bounded") as m_run:
                m_run.return_value = {"ran": True, "exit_code": 0, "stdout": "x" * 4000, "stderr": ""}
                p_trunc = environments.probe(env_spec, content_digest_packages=["gx-bigpkg"])
            self.assertNotEqual(p_trunc["status"], "HEALTHY")
            self.assertIsNone(p_trunc["package_content_sha256"]["gx-bigpkg"])

            # Runtime conflict semantics: missing / incomparable stays None (never blocks ordinary jobs)
            adm_x = {
                "method_dependencies": {
                    "package_content_digest_spec": pkg_digest.DIGEST_SPEC,
                    "package_content_sha256:gx-bigpkg": sha_x,
                }
            }
            self.assertIsNone(pkg_digest.runtime_dependency_conflict(adm_x, {"status": "SUCCEEDED"}))
            self.assertIsNone(
                pkg_digest.runtime_dependency_conflict(
                    adm_x,
                    {"runtime_dependencies": {"digest_spec": "other.spec/99", "package_content_sha256": {"gx-bigpkg": "0" * 64}}},
                )
            )

            # Real X -> Y -> X test on GX v6_jobs + JobService!
            (pkg / "__init__.py").write_text("VAL = 'Y'\n", encoding="utf-8")
            sha_y = environments.probe(env_spec, content_digest_packages=["gx-bigpkg"])["package_content_sha256"]["gx-bigpkg"]
            self.assertNotEqual(sha_x, sha_y)
            (pkg / "__init__.py").write_text("VAL = 'X'\n", encoding="utf-8")

            with ResearchStudy(work / "study_xyx") as study:
                conn, rid = study.conn, study.run_id
                # Register synthetic method + environment
                ctx_adm = Ctx(conn=conn, principal=Principal(subject="test", scope="operator"))
                shipped.ensure(ctx_adm, shipped.GRID)
                environments.register(conn, env_spec, actor="test")
                script = work / "worker_xyx.py"
                script.write_text(
                    "import json, os, sys, gx_bigpkg\n"
                    "os.makedirs(sys.argv[1], exist_ok=True)\n"
                    "open(os.path.join(sys.argv[1], 'out.json'), 'w').write(json.dumps({'val': gx_bigpkg.VAL}))\n",
                    encoding="utf-8",
                )
                bundle = json.loads(ids.canonical_json(registry.candidate(conn, shipped.GRID)["bundle"]))
                bundle.pop("parser", None)
                bundle["manifest"]["capability_id"] = "xyx-probe"
                bundle["manifest"]["version"] = "1"
                bundle["manifest"]["env_id"] = "ut-bigpkg"
                bundle["manifest"]["outputs"] = [{"kind": "file:analysis", "name": "out.json", "required": True, "nature": "analysis"}]
                bundle["manifest"]["entry"] = {
                    "argv_template": ["{env.python}", "-B", str(script), "{out.dir}"],
                }
                bundle["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
                registry.register_candidate(ctx_adm, bundle)

                # Directly test all 3 v6_jobs conflict gates on a real DB row with runtime_dependency_conflict:
                # 1) Create an admitted + completed Job A with admission method_dependencies=X and completion runtime_dependencies=Y
                art_svc = ArtifactService(conn)
                in_man = art_svc.make_input_manifest(namespace=f"{rid}/in", run_id=rid, entries=[])
                out_art = art_svc.publish_bytes(
                    namespace=f"{rid}/outA",
                    rel_path="out.json",
                    run_id=rid,
                    kind="json_artifact",
                    media_type="application/json",
                    data=b'{"val":"Y"}',
                    origin="JOB_OUTPUT",
                    job_id="gxj_xyx_A",
                )
                exec_key_k = "k" * 64
                job_a_id = "gxj_xyx_A"
                conn.execute(
                    "UPDATE v6_goals SET status='OPEN' WHERE run_id=?",
                    (rid,),
                )
                br_row = conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=? LIMIT 1", (rid,)).fetchone()
                if br_row is None:
                    dec_art = art_svc.publish_bytes(
                        namespace=f"{rid}/dec", rel_path="dec.json", run_id=rid,
                        kind="decision", media_type="application/json", data=b"{}", origin="BACKEND",
                    )
                    br_id = "br1"
                    conn.execute(
                        "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) "
                        "VALUES(?,?,?,'{\"budget_limits\":{}}','OPEN')",
                        (br_id, rid, dec_art.artifact_ref),
                    )
                else:
                    br_id = br_row["branch_id"]
                    dec_art = None
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                    "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                    "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at,finished_at,outcome_json) "
                    "VALUES(?,?,'xyx-probe','1','ut-bigpkg','SUCCEEDED','idem_A','{}','LOCAL',?,'{}','{}','APPLIED',30,'st','res','2026-12-14T00:00:00Z','2026-12-14T00:00:01Z',?)",
                    (
                        job_a_id,
                        rid,
                        in_man.artifact_ref,
                        ids.canonical_json({
                            "outputs": [{"output_name": "out.json", "artifact_ref": out_art.artifact_ref, "kind": "json_artifact", "sha256": out_art.sha256}],
                            "runtime_dependencies": {"digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256": {"gx-bigpkg": sha_y}},
                        }),
                    ),
                )
                adm_doc = {
                    "schema": "gx.execution-manifest.admission/1",
                    "job_id": job_a_id,
                    "run_id": rid,
                    "owner": {"kind": "graph_node", "node_id": "node_A", "exec_key": exec_key_k},
                    "capability": {"id": "xyx-probe", "version": "1", "sha256": "0" * 64},
                    "inputs": [],
                    "input_manifest": {"artifact_ref": in_man.artifact_ref, "sha256": in_man.sha256},
                    "parameters": {},
                    "runtime": {"python_executable": str(vpy)},
                    "method_dependencies": {
                        "package_content_digest_spec": pkg_digest.DIGEST_SPEC,
                        "package_content_sha256:gx-bigpkg": sha_x,
                    },
                }
                conn.execute(
                    "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256) VALUES(?,?,?)",
                    (job_a_id, ids.canonical_json(adm_doc), ids.sha256_of_obj(adm_doc)),
                )
                execution_manifest.complete(conn, job_a_id)
                conn.commit()

                # Verify physical completion preserved outputs AND recorded explicit runtime_dependency_conflict!
                proof_a = execution_manifest.read_manifest(conn, job_a_id)
                self.assertEqual(proof_a["completion"]["status"], "SUCCEEDED")
                self.assertEqual(proof_a["completion"]["outputs"][0]["artifact_ref"], out_art.artifact_ref)
                self.assertIsNotNone(proof_a["completion"].get("runtime_dependency_conflict"))
                self.assertEqual(proof_a["completion"]["runtime_dependency_conflict"]["mismatches"][0]["admitted_sha256"], sha_x)
                self.assertEqual(proof_a["completion"]["runtime_dependency_conflict"]["mismatches"][0]["observed_sha256"], sha_y)
                self.assertTrue(execution_manifest.has_runtime_dependency_conflict(conn, job_a_id))

                # Insert Node A (SUCCEEDED owner) + Node B (in-flight subscriber to Job A) + Node C (fresh node with same exec_key K)
                req_stub = {"run_id": rid, "capability_version": "xyx-probe@1", "parameters": {}, "input_manifest_ref": in_man.artifact_ref, "binding": {}}
                ident_stub = {"version": 1, "capability": "xyx-probe@1", "manifest_sha256": "0" * 64, "roles": [], "parameters": {}, "runtime": {"python_executable": str(vpy)}, "method_dependencies": adm_doc["method_dependencies"]}
                dec_ref_val = dec_art.artifact_ref if dec_art is not None else conn.execute(
                    "SELECT decision_ref FROM v6_branches WHERE branch_id=?", (br_id,)
                ).fetchone()[0]
                gv_row = conn.execute("SELECT MAX(version) FROM v6_graph_versions WHERE run_id=?", (rid,)).fetchone()
                if gv_row is None or gv_row[0] is None:
                    graph_ver = 1
                    conn.execute(
                        "INSERT INTO v6_graph_versions(run_id,version,sha256,graph_json,decision_ref) VALUES(?,1,'0','{}',?)",
                        (rid, dec_ref_val),
                    )
                else:
                    graph_ver = int(gv_row[0])
                for nid, st, jid, res_ref, rfrom in (
                    ("node_A", "SUCCEEDED", job_a_id, out_art.artifact_ref, None),
                    ("node_B", "RUNNING", job_a_id, None, "node_A"),
                    ("node_C", "PENDING", None, None, None),
                ):
                    conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,operation_key,status,spec_json,exec_key,job_id,result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (nid, rid, br_id, graph_ver, dec_ref_val, f"op_{nid}", st, json.dumps({"capability": "xyx-probe@1", "inputs": []}), exec_key_k, jid, res_ref),
                    )
                    conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256,reused_from) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (nid, rid, f"op_{nid}", "p" * 64, exec_key_k, ids.canonical_json(ident_stub), ids.canonical_json(req_stub), ids.sha256_of_obj(req_stub), rfrom),
                    )
                conn.commit()

                # Gate A: In-flight subscriber Node B MUST NOT settle as REUSED!
                node_b = v6_jobs._node(conn, rid, "node_B")
                fake_svc = mock.Mock()
                fake_svc.status.return_value = {"job_id": job_a_id, "terminal": True, "status": "SUCCEEDED"}
                res_b = v6_jobs._active(conn, node_b, fake_svc)
                self.assertEqual(res_b, "settled")
                row_b = conn.execute("SELECT status, result_ref FROM v6_nodes WHERE node_id='node_B'").fetchone()
                self.assertEqual(row_b["status"], "BLOCKED")
                self.assertIsNone(row_b["result_ref"])

                # Gate B: Subsequent Node C (same exec_key K) MUST NOT see Node A as a cache source!
                cands = conn.execute(
                    "SELECT n.*,a.reused_from FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) "
                    "WHERE n.run_id=? AND n.node_id<>'node_C' AND n.exec_key=? AND n.job_id IS NOT NULL "
                    "AND n.status IN ('SUCCEEDED','REUSED') AND n.result_ref IS NOT NULL",
                    (rid, exec_key_k),
                ).fetchall()
                non_conflicted = [c for c in cands if not execution_manifest.has_runtime_dependency_conflict(conn, c["job_id"])]
                self.assertEqual(non_conflicted, [])

                # Gate C: fence_admission MUST NOT raise ResourceDenied("Equivalent workload already has an owner")
                # because conflicted Job A releases same-key ownership!
                node_c = v6_jobs._node(conn, rid, "node_C")
                plan_c = ids.sha256_of_obj({"run": rid, "graph": graph_ver, "node": "node_C", "spec": json.loads(node_c["spec_json"])})
                conn.execute("UPDATE v6_job_attempts SET plan_key=? WHERE node_id='node_C'", (plan_c,))
                conn.commit()
                req_c = {**req_stub, "binding": {"v6_node_id": "node_C"}}
                req_c_sha = ids.sha256_of_obj(req_c)
                conn.execute("UPDATE v6_job_attempts SET request_json=?, request_sha256=? WHERE node_id='node_C'", (ids.canonical_json(req_c), req_c_sha))
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                    "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                    "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at) "
                    "VALUES('gxj_xyx_C',?,'xyx-probe','1','ut-bigpkg','CREATED','idem_C','{}','LOCAL',?,'{}','{}','NONE',30,'stC','resC','2026-12-14T00:00:02Z')",
                    (rid, in_man.artifact_ref),
                )
                conn.commit()
                v6_jobs.fence_admission(
                    conn, req_c, req_c_sha, f"job:{rid}:op_node_C", "gxj_xyx_C",
                    {}, {"python_executable": str(vpy)}, adm_doc["method_dependencies"], {},
                )
                row_c = conn.execute("SELECT status, job_id FROM v6_nodes WHERE node_id='node_C'").fetchone()
                self.assertEqual(row_c["status"], "RUNNING")
                self.assertEqual(row_c["job_id"], "gxj_xyx_C")

    # ------------------------------------------------------------------
    # 2. Codex A4 Suite 1 + Claude G-261: method-scoped duplicate verifier_id vs sibling method N
    # ------------------------------------------------------------------
    def test_02_method_scoped_duplicate_verifier_id_blocks_m_allows_sibling_n(self):
        # Construct an in-memory synthetic closure with 2 distinct verifier packages registering
        # the same verifier_id "org.test.dup/1" inside package P's effective closure.
        from gx_core.plugins.author_api import Contributions, VerifierContribution
        from gx_core.plugins.loader import LoadedPlugin, Registry as PluginRegistry
        from gx_core.plugins.manifest import Manifest

        pin_v1 = Pin("org.test.v1", "1.0.0", "1" * 64)
        pin_v2 = Pin("org.test.v2", "1.0.0", "2" * 64)
        pin_p = Pin("org.test.pkg_p", "1.0.0", "a" * 64)

        def _dummy_eval(**kw):
            return {}

        c_v1 = Contributions(workflows={}, tools={}, capabilities={}, goal_methods={}, goal_tools={}, research_modules={},
                             verifiers={"org.test.dup/1": VerifierContribution("org.test.dup/1", "v1/1.0", _dummy_eval)})
        c_v2 = Contributions(workflows={}, tools={}, capabilities={}, goal_methods={}, goal_tools={}, research_modules={},
                             verifiers={"org.test.dup/1": VerifierContribution("org.test.dup/1", "v2/1.0", _dummy_eval)})
        c_p = Contributions(workflows={}, tools={}, capabilities={}, goal_methods={}, goal_tools={}, research_modules={}, verifiers={})
        fake_reg = PluginRegistry(
            plugins={
                pin_p: LoadedPlugin(pin_p, mock.Mock(spec=Manifest), None, c_p, {}),
                pin_v1: LoadedPlugin(pin_v1, mock.Mock(spec=Manifest), None, c_v1, {}),
                pin_v2: LoadedPlugin(pin_v2, mock.Mock(spec=Manifest), None, c_v2, {}),
            },
            order=(("org.test.pkg_p", "1.0.0"), ("org.test.v1", "1.0.0"), ("org.test.v2", "1.0.0")),
            failures={},
        )

        # Method M explicitly declares conflicting verifier_id; sibling Method N does NOT declare it.
        manifest_m = {
            "capability_id": "cap-m",
            "version": "1",
            "applicable_domain": {"gx.method_contract/1": {"verifier": {"id": "org.test.dup/1"}}},
        }
        manifest_n = {
            "capability_id": "cap-n",
            "version": "1",
            "applicable_domain": {},
        }
        mod_binding = {
            "descriptor": {
                "capability_version": "cap-m@1",
                "plugin": {"id": pin_p.id, "version": pin_p.version, "sha256": pin_p.digest},
                "provider_closure": [
                    {"id": pin_p.id, "version": pin_p.version, "sha256": pin_p.digest},
                    {"id": pin_v1.id, "version": pin_v1.version, "sha256": pin_v1.digest},
                    {"id": pin_v2.id, "version": pin_v2.version, "sha256": pin_v2.digest},
                ],
            }
        }
        ep_p = {
            "provider": {"id": pin_p.id, "version": pin_p.version, "sha256": pin_p.digest},
            "dependencies": [
                {"id": pin_v1.id, "version": pin_v1.version, "sha256": pin_v1.digest},
                {"id": pin_v2.id, "version": pin_v2.version, "sha256": pin_v2.digest},
            ],
        }

        with mock.patch("gx_core.plugins.goal.effective_provider", return_value=ep_p), \
             mock.patch("gx_core.plugins.goal._load", return_value=fake_reg):
            # Method M MUST fail loud before launch listing conflicting providers!
            with self.assertRaises(SchemaInvalid) as ctx_err:
                goal_plugins.check_method_verifier_closure(None, None, "cap-m@1", manifest_m, module_binding=mod_binding)
            self.assertEqual(ctx_err.exception.details.get("reason"), "ambiguous_verifier_registration")
            self.assertIn("org.test.v1@1.0.0", str(ctx_err.exception))
            self.assertIn("org.test.v2@1.0.0", str(ctx_err.exception))

            # Sibling Method N in the SAME package P MUST succeed cleanly!
            self.assertIsNone(
                goal_plugins.check_method_verifier_closure(None, None, "cap-n@1", manifest_n, module_binding=mod_binding)
            )

        # Clean method whose effective_provider has ONLY V1 succeeds even if unrelated V2 exists in catalog!
        clean_reg = PluginRegistry(
            plugins={
                pin_p: LoadedPlugin(pin_p, mock.Mock(spec=Manifest), None, c_p, {}),
                pin_v1: LoadedPlugin(pin_v1, mock.Mock(spec=Manifest), None, c_v1, {}),
            },
            order=(("org.test.pkg_p", "1.0.0"), ("org.test.v1", "1.0.0")),
            failures={},
        )
        ep_clean = {
            "provider": {"id": pin_p.id, "version": pin_p.version, "sha256": pin_p.digest},
            "dependencies": [{"id": pin_v1.id, "version": pin_v1.version, "sha256": pin_v1.digest}],
        }
        with mock.patch("gx_core.plugins.goal.effective_provider", return_value=ep_clean), \
             mock.patch("gx_core.plugins.goal._load", return_value=clean_reg):
            checked = goal_plugins.check_method_verifier_closure(None, None, "cap-m@1", manifest_m, module_binding=mod_binding)
            self.assertEqual(checked["verifier_id"], "org.test.dup/1")
            self.assertEqual(checked["verifier_digest"], pin_v1.digest)

    # ------------------------------------------------------------------
    # 3. Codex A4 Suite 2 + Claude G-261: bio-verifier@2.0.0 + full-root /4 + monotonic v1->v2 refutation
    # ------------------------------------------------------------------
    def test_03_bio_verifier_v2_official_schema_and_monotonic_v1_to_v2_refutation(self):
        # Verify org.gx.bio-verifier@2.0.0 bootstraps cleanly and matches its digest
        bv2_dig = package_digest(BIO_VERIFIER_V2_DIR)
        reg = plugin_loader.bootstrap(selected=[("org.gx.bio-verifier", "2.0.0")])
        self.assertEqual(reg.failures, {})
        lp = reg.get("org.gx.bio-verifier", "2.0.0", bv2_dig)
        contrib = lp.contributions.verifiers["org.gx.bio.structure_verifier/2"]
        verifier = job_verification.OutputVerifier(
            operator_version=contrib.operator_version,
            evaluate=contrib.evaluate,
            verifier_id=contrib.verifier_id,
            verifier_digest=bv2_dig,
            verifier_scope="independent_package",
            sandboxed=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cif_6ben = FIXTURES_DIR / "6ben" / "6BEN.cif"
            ts_6ben = json.loads((FIXTURES_DIR / "6ben" / "target-6ben.json").read_text(encoding="utf-8"))

            with ResearchStudy(work / "study_v2") as study:
                conn, rid = study.conn, study.run_id
                arts = ArtifactService(conn)
                ts_art = arts.publish_bytes(
                    namespace=f"{rid}/inputs",
                    rel_path="target_spec.json",
                    run_id=rid,
                    kind="target_spec",
                    media_type="application/json",
                    data=ids.canonical_json(ts_6ben).encode("utf-8"),
                    origin="INGEST",
                )
                ref_art = arts.publish_bytes(
                    namespace=f"{rid}/inputs",
                    rel_path="6BEN.cif",
                    run_id=rid,
                    kind="structure_cif",
                    media_type="chemical/x-mmcif",
                    data=cif_6ben.read_bytes(),
                    origin="INGEST",
                )
                admission = {
                    "inputs": [
                        {"role": "target_spec", "artifact_ref": ts_art.artifact_ref, "sha256": ts_art.sha256},
                        {"role": "reference_structure", "artifact_ref": ref_art.artifact_ref, "sha256": ref_art.sha256},
                    ]
                }
                manifest_doc = {"inputs": [{"role": "target_spec"}, {"role": "reference_structure"}]}

                # 3a. Valid /4 cohort on 6BEN passes official Draft 2020-12 root schema + closure + D-AA chirality!
                cohort = _build_valid_cohort_v4(
                    job_id="gxj_6ben_ok",
                    capability="macrocycle-test@1",
                    cif_path=cif_6ben,
                    cif_rel="6BEN.cif",
                    member_id="m_6ben",
                    sequence="RQPQREPQ",
                    polymer_type="peptide_l",
                    binder_chain="A",
                    comp_ids=["DAR", "GLN", "DPR", "DGN", "ARG", "DGL", "PRO", "GLN"],
                )
                coh_path = work / "candidate-cohort.json"
                coh_path.write_text(json.dumps(cohort), encoding="utf-8")
                staged = {
                    "candidate-cohort.json": (coh_path, _sha256_file(coh_path)),
                    "6BEN.cif": (cif_6ben, _sha256_file(cif_6ben)),
                }
                rec = verifier.assess(
                    conn=conn,
                    run_id=rid,
                    job_id="gxj_6ben_ok",
                    capability="macrocycle-test@1",
                    staged_files=staged,
                    admission=admission,
                    manifest_doc=manifest_doc,
                )
                doc = rec.document
                self.assertEqual(doc["overall_scientific_verdict"], "VERIFIED", doc)
                self.assertTrue(doc["schema_validation"]["valid"])
                self.assertTrue(doc["schema_validation"]["checked"])
                self.assertEqual(doc["schema_validation"]["schema_sha256"], EXPECTED_SCI_SCHEMA_SHA)
                self.assertEqual(doc["verifier_digest_spec"], pkg_digest.DIGEST_SPEC)
                # Matches environments.probe single-source digest!
                probe_res = environments.probe(
                    {"env_id": "self", "kind": "VENV", "python_executable": sys.executable, "requirements": {"gx-bio-entity": ">=1.0.0"}},
                    content_digest_packages=["gx-bio-entity"],
                )
                self.assertEqual(doc["verifier_library_sha256"], probe_res["package_content_sha256"]["gx-bio-entity"])
                # Pure file-byte structure_sha256 preserved separately from gx.entity_digest/2!
                row0 = doc["consumption_eligibility"][0]
                self.assertEqual(row0["eligibility_status"], "ELIGIBLE")
                self.assertEqual(row0["structure_sha256"], _sha256_file(cif_6ben))
                self.assertEqual(row0["member_entity_digest_version"], "gx.entity_digest/2")
                self.assertNotEqual(row0["member_entity_sha256"], row0["structure_sha256"])

                # 3b. Legacy /3 cohort and /4 with extra private keys MUST fail full-root Draft202012Validator!
                bad_v3 = dict(cohort, schema="gx.candidate_cohort/3")
                bad_v3_path = work / "bad_v3.json"
                bad_v3_path.write_text(json.dumps(bad_v3), encoding="utf-8")
                rec_v3 = verifier.assess(
                    conn=conn, run_id=rid, job_id="gxj_v3", capability="macrocycle-test@1",
                    staged_files={"candidate-cohort.json": (bad_v3_path, _sha256_file(bad_v3_path)), "6BEN.cif": (cif_6ben, _sha256_file(cif_6ben))},
                    admission=admission, manifest_doc=manifest_doc,
                )
                self.assertFalse(rec_v3.document["schema_validation"]["valid"])
                self.assertEqual(rec_v3.document["overall_scientific_verdict"], "UNASSESSED")
                self.assertEqual(rec_v3.document["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_UNASSESSED")

                bad_extra = json.loads(json.dumps(cohort))
                bad_extra["candidates"][0]["illegal_extra_field"] = 123
                bad_ex_path = work / "bad_extra.json"
                bad_ex_path.write_text(json.dumps(bad_extra), encoding="utf-8")
                rec_ex = verifier.assess(
                    conn=conn, run_id=rid, job_id="gxj_ex", capability="macrocycle-test@1",
                    staged_files={"candidate-cohort.json": (bad_ex_path, _sha256_file(bad_ex_path)), "6BEN.cif": (cif_6ben, _sha256_file(cif_6ben))},
                    admission=admission, manifest_doc=manifest_doc,
                )
                self.assertFalse(rec_ex.document["schema_validation"]["valid"])
                self.assertEqual(rec_ex.document["overall_scientific_verdict"], "UNASSESSED")

                # 3c. Claude G-261 Constraint 1: Monotonic cross-generation refutation (v1 refuted -> v2 ELIGIBLE STILL BLOCKED!)
                # Record a v1 receipt refuting (m_6ben, file_sha)
                file_sha = _sha256_file(cif_6ben)
                coh_art = arts.publish_bytes(
                    namespace=f"{rid}/coh", rel_path="candidate-cohort.json", run_id=rid,
                    kind="candidate_cohort", media_type="application/json",
                    data=coh_path.read_bytes(), origin="JOB_OUTPUT", job_id="gxj_v2_repub",
                )
                cif_art = arts.publish_bytes(
                    namespace=f"{rid}/coh", rel_path="6BEN.cif", run_id=rid,
                    kind="structure_cif", media_type="chemical/x-mmcif",
                    data=cif_6ben.read_bytes(), origin="JOB_OUTPUT", job_id="gxj_v2_repub",
                )
                v1_refute_receipt = {
                    "schema": "gx.sci_verification_receipt/1",
                    "job_id": "gxj_v1_refute",
                    "run_id": rid,
                    "capability": "macrocycle-test@1",
                    "operator_version": "org.gx.bio-verifier/1.0.0+gx.bio_entity/1.0.0",
                    "verifier_id": "org.gx.bio.structure_verifier/1",
                    "overall_scientific_verdict": "CONTRADICTED",
                    "published_outputs": [{"output_name": "6BEN.cif", "sha256": file_sha}],
                    "consumption_eligibility": [
                        {
                            "member_id": "m_6ben",
                            "structure_sha256": file_sha,
                            "criteria_sha256": "",
                            "downstream_purpose": p,
                            "eligibility_status": "INELIGIBLE_CONTRADICTED",
                            "reason": "v1_chirality_refuted",
                        }
                        for p in ("general_downstream", "backbone_downstream")
                    ],
                }
                v1_rec_art = arts.publish_bytes(
                    namespace=f"{rid}/rec1", rel_path="rec1.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(v1_refute_receipt).encode("utf-8"), origin="BACKEND", job_id="gxj_v1_refute",
                )
                consumption_gate.record_receipt_and_eligibility(
                    conn,
                    run_id=rid,
                    job_id="gxj_v1_refute",
                    capability="macrocycle-test@1",
                    receipt_artifact_ref=v1_rec_art.artifact_ref,
                    receipt_sha256=v1_rec_art.sha256,
                    receipt_doc=v1_refute_receipt,
                    published_by_name={
                        "6BEN.cif": {"artifact_ref": cif_art.artifact_ref, "sha256": file_sha},
                        "candidate-cohort.json": {"artifact_ref": coh_art.artifact_ref, "sha256": coh_art.sha256},
                    },
                    settlement_event_id=10,
                )
                # Now record v2 receipt claiming (m_6ben, file_sha) is ELIGIBLE with gx.entity_digest/2!
                v2_rec_art = arts.publish_bytes(
                    namespace=f"{rid}/rec2", rel_path="rec2.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(doc).encode("utf-8"), origin="BACKEND", job_id="gxj_v2_repub",
                )
                consumption_gate.record_receipt_and_eligibility(
                    conn,
                    run_id=rid,
                    job_id="gxj_v2_repub",
                    capability="macrocycle-test@1",
                    receipt_artifact_ref=v2_rec_art.artifact_ref,
                    receipt_sha256=v2_rec_art.sha256,
                    receipt_doc=doc,
                    published_by_name={
                        "6BEN.cif": {"artifact_ref": cif_art.artifact_ref, "sha256": file_sha},
                        "candidate-cohort.json": {"artifact_ref": coh_art.artifact_ref, "sha256": coh_art.sha256},
                    },
                    settlement_event_id=20,
                )
                conn.commit()
                # Downstream consumption gate MUST STILL BLOCK m_6ben on BOTH cohort and direct structure paths!
                for target_ref in (coh_art.artifact_ref, cif_art.artifact_ref):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                        consumption_gate.check_artifact_consumable(
                            conn,
                            rid,
                            target_ref,
                            consumer_capability="protenix-v2-fold@1",
                            consumption_path="direct_artifact_ref",
                            explicit_purpose=consumption_gate.PURPOSE_GENERAL,
                        )

    # ------------------------------------------------------------------
    # 4. Real cyclic controls (4DJS, 7BOB, 6RLV, 6BEN) + negative controls
    # ------------------------------------------------------------------
    def test_04_real_cyclic_controls_and_negative_controls(self):
        controls = [
            ("4DJS", FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_head_tail_4djs.cif.gz", "head_to_tail_amide", "L"),
            ("7BOB", FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_disulfide_7bob.cif.gz", "disulfide", "L"),
            ("6RLV", FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_isopeptide_6rlv.cif.gz", "isopeptide", "L"),
            ("6BEN", FIXTURES_DIR / "6ben" / "6BEN.cif", "head_to_tail_amide", "A"),
        ]
        for tag, path, chem, chain_id in controls:
            res = gbe.assess_complex(path, binder_chains=[chain_id], chemistry=chem)
            self.assertEqual(res["closure"]["verdict"], "PASS", f"{tag}: {res['closure']}")
            self.assertEqual(res["chirality"]["verdict"], "PASS", f"{tag}: {res['chirality']}")
            self.assertEqual(res["member_entity_digest_version"], "gx.entity_digest/2")
            self.assertNotEqual(res["member_entity_sha256"], res["structure_sha256"])

        # Non-head-to-tail chemistry NEVER falls back to C_last - N_first!
        eb_4djs = gbe.parse_structure(FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_head_tail_4djs.cif.gz")
        cl_lactam = gbe.check_closure(eb_4djs, eb_4djs.polymers()[0], chemistry="lactam")
        self.assertEqual(cl_lactam["verdict"], "UNASSESSED", cl_lactam)

        # Externalized tighter threshold flips 4DJS (1.3465 A) to FAIL and echoes threshold!
        res_tight = gbe.assess_complex(
            FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_head_tail_4djs.cif.gz",
            binder_chains=["L"],
            chemistry="head_to_tail_amide",
            evaluation_criteria={"topology": {"bond_range_angstrom": [1.28, 1.32]}},
        )
        self.assertEqual(res_tight["closure"]["verdict"], "FAIL")
        self.assertEqual(res_tight["closure"]["accepted_range_angstrom"], [1.28, 1.32])

        # Duval stereochemistry preservation (D-AA != L-AA; cyclic rotations equal!)
        k1 = gbe.canonical_cyclic_key("RQPQREPQ", "head_to_tail_amide", comp_ids=["DAR", "GLN", "DPR", "DGN", "ARG", "DGL", "PRO", "GLN"])
        k2 = gbe.canonical_cyclic_key("QPQREPQR", "head_to_tail_amide", comp_ids=["GLN", "DPR", "DGN", "ARG", "DGL", "PRO", "GLN", "DAR"])
        k_l = gbe.canonical_cyclic_key("RQPQREPQ", "head_to_tail_amide", comp_ids=["ARG", "GLN", "PRO", "GLN", "ARG", "GLU", "PRO", "GLN"])
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k_l)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Negative control A: Multi-model ensemble WITHOUT representative whose models diverge -> UNASSESSED!
            div_cif = work / "divergent_ensemble.cif"
            _write_minimal_cyclic_cif(div_cif, models=[(1, 1.33), (2, 4.50)], representative_id=None)
            res_div = gbe.assess_complex(div_cif, binder_chains=["A"], chemistry="head_to_tail_amide")
            self.assertEqual(res_div["closure"]["verdict"], "UNASSESSED", res_div["closure"])
            # Same file WITH explicit _pdbx_nmr_representative.conformer_id = 1 -> PASS!
            rep_cif = work / "rep_ensemble.cif"
            _write_minimal_cyclic_cif(rep_cif, models=[(1, 1.33), (2, 4.50)], representative_id="1")
            res_rep = gbe.assess_complex(rep_cif, binder_chains=["A"], chemistry="head_to_tail_amide")
            self.assertEqual(res_rep["closure"]["verdict"], "PASS", res_rep["closure"])

            # Negative control B: Chiral mirror reflection (z -> -z) on 6BEN -> FAIL (8/8 inverted)!
            st_inv = gemmi.read_structure(str(FIXTURES_DIR / "6ben" / "6BEN.cif"))
            for m in st_inv:
                for ch in m:
                    for r in ch:
                        for a in r:
                            a.pos.z = -a.pos.z
            inv_cif = work / "6ben_inverted.cif"
            st_inv.make_mmcif_document().write_file(str(inv_cif))
            res_inv = gbe.assess_complex(inv_cif, binder_chains=["A"], chemistry="head_to_tail_amide", model_name="1")
            self.assertEqual(res_inv["chirality"]["verdict"], "FAIL")
            self.assertEqual(res_inv["chirality"]["inverted_centers"], 8)

            # Negative control C: D->L comp_id proxy substitution on 6BEN against reference 6BEN -> FAIL (4 proxies)!
            st_proxy = gemmi.read_structure(str(FIXTURES_DIR / "6ben" / "6BEN.cif"))
            d_to_l = {"DAR": "ARG", "DPR": "PRO", "DGN": "GLN", "DGL": "GLU"}
            for m in st_proxy:
                for ch in m:
                    for r in ch:
                        if r.name in d_to_l:
                            r.name = d_to_l[r.name]
            proxy_cif = work / "6ben_proxy.cif"
            st_proxy.make_mmcif_document().write_file(str(proxy_cif))
            res_proxy = gbe.assess_complex(
                proxy_cif,
                reference_structure_path=FIXTURES_DIR / "6ben" / "6BEN.cif",
                binder_chains=["A"],
                chemistry="head_to_tail_amide",
                model_name="1",
            )
            self.assertEqual(res_proxy["chirality"]["verdict"], "FAIL")
            self.assertEqual(res_proxy["chirality"]["proxy_residue_substitution_count"], 4)

    # ------------------------------------------------------------------
    # 5. Multi-backend handoff: linear golden parity + cyclic/D-AA AF3/Protenix/Boltz2 + AF2 skip + Kabsch RMSD
    # ------------------------------------------------------------------
    def test_05_multi_backend_handoff_and_kabsch_rmsd(self):
        # 5a. Linear RNA aptamer + ATP ligand golden byte-parity vs Step 4B
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rna_atp.pdb"
            p.write_text(
                "ATOM      1  P     A A   1       0.000   0.000   0.000  1.00 20.00           P\n"
                "ATOM      2  C4'   A A   1       1.500   0.000   0.000  1.00 20.00           C\n"
                "ATOM      3  C3'   A A   1       2.000   1.200   0.000  1.00 20.00           C\n"
                "ATOM      4  C1'   A A   1       2.800   0.000   0.000  1.00 20.00           C\n"
                "ATOM      5  O2'   A A   1       3.100   1.200   0.000  1.00 20.00           O\n"
                "ATOM      6  N9    A A   1       3.800   0.000   0.000  1.00 20.00           N\n"
                "HETATM    7  PG  ATP B   1      10.000   0.000   0.000  1.00 20.00           P\n"
                "HETATM    8  O1G ATP B   1      11.200   0.000   0.000  1.00 20.00           O\n"
                "END\n",
                encoding="utf-8",
            )
            eb = gbe.parse_structure(p)
            sel = gbe.select_bound_entities(
                eb,
                binder_chains=["A"],
                target_spec={"schema": "gx.target_spec/2", "entities": [{"role": "receptor", "molecule": "ligand", "chain": "B", "ccd_codes": ["ATP"]}]},
            )
            af3_old, sk1, _ = gbe.serialize_af3_request(sel, name="apt1", seed=42)
            af3_new, sk2, _ = gbe.serialize_handoff(sel, backend="af3", name="apt1", seed=42)
            self.assertIsNone(sk1)
            self.assertEqual(ids.canonical_json(af3_old), ids.canonical_json(af3_new))
            ptx_old, sk3 = gbe.serialize_protenix_request(sel, name="apt1")
            ptx_new, sk4, _ = gbe.serialize_handoff(sel, backend="protenix", name="apt1")
            self.assertIsNone(sk3)
            self.assertEqual(ids.canonical_json(ptx_old), ids.canonical_json(ptx_new))

        # 5b. Cyclic D-AA 6BEN across AF3, Protenix, Boltz-2, and AF2
        eb_6ben = gbe.parse_structure(FIXTURES_DIR / "6ben" / "6BEN.cif")
        sel_6ben = gbe.select_bound_entities(eb_6ben, binder_chains=["A"])
        link_ht = gbe.CovalentLinkSpec(chemistry="head_to_tail_amide")

        # AF3 cyclic + D-AA: gemmi.cif userCCD + bondedAtomPairs
        if CCD_MIRROR_DIR.is_dir():
            af3_c, af3_sk, _ = gbe.serialize_handoff(
                sel_6ben, backend="af3", name="mc_6ben", seed=7, covalent_links=link_ht, ccd_mirror=CCD_MIRROR_DIR,
            )
            self.assertIsNone(af3_sk, af3_sk)
            self.assertIn("userCCD", af3_c)
            self.assertIn("bondedAtomPairs", af3_c)
            self.assertIn([["A", 8, "C"], ["A", 1, "N"]], af3_c["bondedAtomPairs"])
            self.assertEqual(af3_c["sequences"][0]["ligand"]["ccdCodes"][0], "GX_DAR")
            # Round-trip userCCD cleanly via gemmi.cif
            ccd_doc = gemmi.cif.read_string(af3_c["userCCD"])
            self.assertGreaterEqual(len(ccd_doc), 1)
            for blk in ccd_doc:
                atoms = [gemmi.cif.as_string(v) for v in blk.find_values("_chem_comp_atom.atom_id")]
                self.assertNotIn("OXT", atoms)
                self.assertNotIn("HXT", atoms)

        # Protenix cyclic + D-AA
        ptx_c, ptx_sk, _ = gbe.serialize_handoff(sel_6ben, backend="protenix", name="mc_6ben", covalent_links=link_ht)
        self.assertIsNone(ptx_sk)
        self.assertEqual(ptx_c[0]["covalent_bonds"][0]["position1"], 8)
        self.assertEqual(ptx_c[0]["covalent_bonds"][0]["atom1"], "C")
        self.assertEqual(ptx_c[0]["covalent_bonds"][0]["position2"], 1)
        self.assertEqual(ptx_c[0]["covalent_bonds"][0]["atom2"], "N")
        self.assertEqual(len(ptx_c[0]["sequences"][0]["proteinChain"]["modifications"]), 4)
        # Protenix explicit skip when non-canonical disabled
        ptx_no, ptx_no_sk, _ = gbe.serialize_handoff(
            sel_6ben, backend="protenix", name="mc_6ben", covalent_links=link_ht, allow_non_canonical_modifications=False,
        )
        self.assertIsNone(ptx_no)
        self.assertIn("protenix_unsupported_d_aa", ptx_no_sk)

        # Boltz-2 cyclic + D-AA + disulfide constraints
        b2_c, b2_sk, _ = gbe.serialize_handoff(sel_6ben, backend="boltz2", name="mc_6ben", covalent_links=link_ht)
        self.assertIsNone(b2_sk)
        self.assertTrue(b2_c["sequences"][0]["protein"]["cyclic"])
        self.assertEqual(len(b2_c["sequences"][0]["protein"]["modifications"]), 4)

        eb_7bob = gbe.parse_structure(FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_disulfide_7bob.cif.gz")
        sel_7bob = gbe.select_bound_entities(eb_7bob, binder_chains=["L"])
        b2_ss, b2_ss_sk, _ = gbe.serialize_handoff(
            sel_7bob, backend="boltz2", name="mc_7bob", covalent_links=gbe.CovalentLinkSpec(chemistry="disulfide"),
        )
        self.assertIsNone(b2_ss_sk)
        self.assertEqual(b2_ss["constraints"][0]["bond"], {"atom1": ["L", 1, "SG"], "atom2": ["L", 6, "SG"]})

        # Stock AF2 on D-AA -> explicit skip_reason (NEVER silent D->L proxy!)
        af2_c, af2_sk, _ = gbe.serialize_handoff(sel_6ben, backend="af2", name="mc_6ben", covalent_links=link_ht)
        self.assertIsNone(af2_c)
        self.assertIn("af2_unsupported_d_aa", af2_sk)

        # Stock AF2 on L-AA head-to-tail 4DJS -> allowed with cyclic_offset=True
        eb_4djs = gbe.parse_structure(FIXTURES_DIR / "cyclic_closure_controls" / "cpsea_head_tail_4djs.cif.gz")
        sel_4djs = gbe.select_bound_entities(eb_4djs, binder_chains=["L"])
        af2_l, af2_l_sk, _ = gbe.serialize_handoff(sel_4djs, backend="af2", name="mc_4djs", covalent_links=link_ht)
        self.assertIsNone(af2_l_sk)
        self.assertTrue(af2_l["chains"][0]["cyclic_offset"])

        # 5c. Kabsch receptor-aligned RMSD (exact rigid motion + shifted ligand)
        rng = np.random.default_rng(12345)
        rec_ref = rng.normal(size=(12, 3)) * 5.0
        lig_ref = rng.normal(size=(6, 3)) * 3.0 + np.array([15.0, 0.0, 0.0])
        # Build proper rotation matrix via QR
        q_mat, _ = np.linalg.qr(rng.normal(size=(3, 3)))
        if np.linalg.det(q_mat) < 0:
            q_mat[:, -1] *= -1
        shift = np.array([7.5, -3.2, 11.1])
        rec_rot = rec_ref @ q_mat + shift
        lig_rot_shifted = (lig_ref + np.array([3.0, 0.0, 0.0])) @ q_mat + shift

        r_est, t_est, rec_rmsd = gbe.kabsch_align(rec_rot, rec_ref)
        self.assertAlmostEqual(rec_rmsd, 0.0, places=6)
        self.assertAlmostEqual(float(np.linalg.det(r_est)), 1.0, places=6)
        lig_in_ref = lig_rot_shifted @ r_est + t_est
        lig_iface_rmsd = float(np.sqrt(np.mean(np.sum((lig_in_ref - lig_ref) ** 2, axis=1))))
        self.assertAlmostEqual(lig_iface_rmsd, 3.0, places=6)

    # ------------------------------------------------------------------
    # 6. Static architectural gates
    # ------------------------------------------------------------------
    def test_06_static_gates_frozen_struct_math_and_zero_core_domain_leakage(self):
        # 6a. Frozen gx_struct_math MUST have 0 bytes changed vs b4fa0133!
        diff_out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "b4fa0133", "--", "gx-h/gx_libs/gx_struct_math"],
            text=True,
        )
        self.assertEqual(diff_out, "", "Frozen gx_struct_math MUST remain 0 bytes changed!")

        # 6b. Step 5 gx_core modules MUST have ZERO domain-specific terms!
        forbidden_core_terms = ("gx_bio_entity", "macrocycle", "rfpeptides", "nacraft", "D_AA3", "head_to_tail_amide")
        for rel in (
            "gx_core/capabilities/pkg_digest.py",
            "gx_core/capabilities/environments.py",
            "gx_core/jobs/verification.py",
            "gx_core/plugins/goal.py",
        ):
            src = (HARNESS_ROOT / rel).read_text(encoding="utf-8")
            for term in forbidden_core_terms:
                self.assertNotIn(term, src, f"Domain term {term!r} leaked into {rel}")

        # 6c. org.gx.bio-verifier@2.0.0 MUST NOT carry any duplicate schema copy & imports only stdlib!
        bv2_files = sorted(p.name for p in BIO_VERIFIER_V2_DIR.iterdir())
        self.assertEqual(bv2_files, ["gx_plugin.json", "plugin.py"])

        # 6d. gx_bio_entity package MUST NOT import gx_struct_math or hardcode a D_AA3 dict!
        import ast
        pkg_src_dir = HARNESS_ROOT / "gx_libs" / "gx_bio_entity_pkg" / "src" / "gx_bio_entity"
        for py in sorted(pkg_src_dir.glob("*.py")):
            txt = py.read_text(encoding="utf-8")
            tree = ast.parse(txt, filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("gx_struct_math", alias.name, f"{py.name} imports legacy gx_struct_math")
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotIn("gx_struct_math", str(node.module or ""), f"{py.name} imports from legacy gx_struct_math")
            self.assertNotIn("D_AA3", txt, f"{py.name} must use Gemmi ResidueKind.AAD, never hardcoded D_AA3")

    # ------------------------------------------------------------------
    # 7. Codex G-262 + Claude G-263 closure: late-subscriber race, fixed-sig verifier,
    #    registration-time shape check, sibling N declaring unique w, exec_key stability
    # ------------------------------------------------------------------
    def test_07_g262_g263_late_subscriber_race_fixed_sig_verifier_and_exec_key_stability(self):
        # 7a. Codex P1-3 + Claude F3: fixed-signature sandboxed callback WITHOUT **kwargs MUST succeed!
        def _legacy_fixed_sig_eval(
            *,
            job_id,
            run_id,
            capability,
            staged_files,
            ctx=None,
            admission=None,
            manifest_doc=None,
            raw_outputs=None,
            documents_out=None,
            staged_docs=None,
            bound_outputs=None,
        ):
            return job_verification.NotApplicable("neutral")

        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "fixed_sig") as study:
                ov = job_verification.OutputVerifier(
                    operator_version="legacy-fixed/1",
                    evaluate=_legacy_fixed_sig_eval,
                    verifier_id="org.test.legacy_fixed/1",
                    verifier_digest="f" * 64,
                    verifier_scope="independent_package",
                    sandboxed=True,
                )
                out = ov.assess(
                    conn=study.conn,
                    run_id=study.run_id,
                    job_id="gxj_fixed",
                    capability="legacy-cap@1",
                    staged_files={},
                    admission={"inputs": []},
                    manifest_doc={},
                    raw_outputs=[],
                    documents_out={},
                    staged_docs={},
                    bound_outputs={},
                )
                self.assertIsInstance(out, job_verification.NotApplicable)
                self.assertEqual(out.reason, "neutral")

        # Registration-time verifier callback shape validation (Claude F3)
        from gx_core.plugins.author_api import RegistrationContext
        reg_ctx = RegistrationContext()
        reg_ctx.verifiers.register("org.test.fixed/1", operator_version="v1", evaluate=_legacy_fixed_sig_eval)
        with self.assertRaises(TypeError):
            reg_ctx.verifiers.register("org.test.bad/1", operator_version="v1", evaluate=lambda only_one: {})

        # 7b. Claude F1: v6_method_context.dependencies() MUST NOT add package_content_digest_spec into exec_key!
        from gx_core.p0 import v6_method_context
        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "exec_key_stab") as study:
                fake_method = mock.Mock()
                fake_method.dependencies = lambda cap, exe, *, probe: probe(
                    exe, {"gx-bio-entity": ">=1.0.0"}, content_digest_packages=["gx-bio-entity"]
                )
                with mock.patch("gx_core.p0.v6_method_context.goal.method", return_value=fake_method):
                    dep_vals = v6_method_context.dependencies(study.conn, study.run_id, "cap@1", sys.executable)
                self.assertIn("package_content_sha256:gx-bio-entity", dep_vals)
                self.assertNotIn("package_content_digest_spec", dep_vals)

        # 7c. Codex P1-1 + Claude B1: sibling N declaring unique w succeeds alongside ambiguous v in same closure;
        #     missing / wrong_digest do NOT raise at admission (fall through to settlement UNASSESSED receipt).
        from gx_core.plugins.author_api import Contributions, VerifierContribution
        from gx_core.plugins.loader import LoadedPlugin, Registry as PluginRegistry
        from gx_core.plugins.manifest import Manifest

        pin_p = Pin("org.test.pkg_p2", "1.0.0", "a" * 64)
        pin_v1 = Pin("org.test.v1", "1.0.0", "1" * 64)
        pin_v2 = Pin("org.test.v2", "1.0.0", "2" * 64)
        pin_w = Pin("org.test.w", "1.0.0", "3" * 64)
        empty_c = dict(workflows={}, tools={}, capabilities={}, goal_methods={}, goal_tools={}, research_modules={})
        reg_mix = PluginRegistry(
            plugins={
                pin_p: LoadedPlugin(pin_p, mock.Mock(spec=Manifest), None, Contributions(**empty_c, verifiers={}), {}),
                pin_v1: LoadedPlugin(pin_v1, mock.Mock(spec=Manifest), None, Contributions(**empty_c, verifiers={"org.test.dup/1": VerifierContribution("org.test.dup/1", "v1", _legacy_fixed_sig_eval)}), {}),
                pin_v2: LoadedPlugin(pin_v2, mock.Mock(spec=Manifest), None, Contributions(**empty_c, verifiers={"org.test.dup/1": VerifierContribution("org.test.dup/1", "v2", _legacy_fixed_sig_eval)}), {}),
                pin_w: LoadedPlugin(pin_w, mock.Mock(spec=Manifest), None, Contributions(**empty_c, verifiers={"org.test.uniq_w/1": VerifierContribution("org.test.uniq_w/1", "w1", _legacy_fixed_sig_eval)}), {}),
            },
            order=(("org.test.pkg_p2", "1.0.0"), ("org.test.v1", "1.0.0"), ("org.test.v2", "1.0.0"), ("org.test.w", "1.0.0")),
            failures={},
        )
        ep_mix = {
            "provider": {"id": pin_p.id, "version": pin_p.version, "sha256": pin_p.digest},
            "dependencies": [
                {"id": p.id, "version": p.version, "sha256": p.digest} for p in (pin_v1, pin_v2, pin_w)
            ],
        }
        mb = {"descriptor": {"capability_version": "cap-m@1", "plugin": ep_mix["provider"], "provider_closure": [ep_mix["provider"], *ep_mix["dependencies"]]}}
        with mock.patch("gx_core.plugins.goal.effective_provider", return_value=ep_mix), \
             mock.patch("gx_core.plugins.goal._load", return_value=reg_mix):
            # M declares ambiguous org.test.dup/1 -> fails loud before launch!
            with self.assertRaises(SchemaInvalid) as err_m:
                goal_plugins.check_method_verifier_closure(
                    None, None, "cap-m@1", {"applicable_domain": {"gx.method_contract/1": {"verifier": {"id": "org.test.dup/1"}}}}, module_binding=mb,
                )
            self.assertEqual(err_m.exception.details["reason"], "ambiguous_verifier_registration")
            # Sibling N declares unique org.test.uniq_w/1 in the SAME closure -> succeeds!
            res_n = goal_plugins.check_method_verifier_closure(
                None, None, "cap-n@1", {"applicable_domain": {"gx.method_contract/1": {"verifier": {"id": "org.test.uniq_w/1", "digest": pin_w.digest}}}}, module_binding=mb,
            )
            self.assertEqual(res_n["verifier_id"], "org.test.uniq_w/1")
            # Missing ID and wrong digest MUST NOT block admission (fall through to settlement UNASSESSED)!
            self.assertIsNone(
                goal_plugins.check_method_verifier_closure(
                    None, None, "cap-miss@1", {"applicable_domain": {"gx.method_contract/1": {"verifier": {"id": "org.test.missing/1"}}}}, module_binding=mb,
                )
            )
            self.assertIsNone(
                goal_plugins.check_method_verifier_closure(
                    None, None, "cap-wrong@1", {"applicable_domain": {"gx.method_contract/1": {"verifier": {"id": "org.test.uniq_w/1", "digest": "0" * 64}}}}, module_binding=mb,
                )
            )

        # 7d. Codex P1-2: late-subscriber race when owner graph node B is STILL RUNNING
        #     after physical Job B already settled SUCCEEDED with runtime_dependency_conflict!
        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "late_sub_race") as study:
                conn, rid = study.conn, study.run_id
                arts = ArtifactService(conn)
                in_man = arts.make_input_manifest(namespace=f"{rid}/in", run_id=rid, entries=[])
                out_art = arts.publish_bytes(
                    namespace=f"{rid}/outB", rel_path="out.json", run_id=rid,
                    kind="json_artifact", media_type="application/json", data=b'{"v":1}',
                    origin="JOB_OUTPUT", job_id="gxj_race_B",
                )
                dec_art = arts.publish_bytes(
                    namespace=f"{rid}/dec", rel_path="dec.json", run_id=rid,
                    kind="decision", media_type="application/json", data=b"{}", origin="BACKEND",
                )
                br_row = conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=? LIMIT 1", (rid,)).fetchone()
                if br_row is None:
                    br_id = "br_race"
                    conn.execute(
                        "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,'{\"budget_limits\":{}}','OPEN')",
                        (br_id, rid, dec_art.artifact_ref),
                    )
                else:
                    br_id = br_row["branch_id"]
                gv_row = conn.execute("SELECT MAX(version) FROM v6_graph_versions WHERE run_id=?", (rid,)).fetchone()
                if gv_row is None or gv_row[0] is None:
                    graph_ver = 1
                    conn.execute(
                        "INSERT INTO v6_graph_versions(run_id,version,sha256,graph_json,decision_ref) VALUES(?,1,'0','{}',?)",
                        (rid, dec_art.artifact_ref),
                    )
                else:
                    graph_ver = int(gv_row[0])

                sha_x, sha_y = "x" * 64, "y" * 64
                ek = "e" * 64
                # Physical Job B already settled SUCCEEDED with conflict X != Y!
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                    "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                    "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at,finished_at,outcome_json) "
                    "VALUES('gxj_race_B',?,'grid','1','env','SUCCEEDED','idem_B','{}','LOCAL',?,'{}','{}','APPLIED',30,'st','res','2026-12-14T00:00:00Z','2026-12-14T00:00:01Z',?)",
                    (rid, in_man.artifact_ref, ids.canonical_json({
                        "outputs": [{"output_name": "out.json", "artifact_ref": out_art.artifact_ref, "kind": "json_artifact", "sha256": out_art.sha256}],
                        "runtime_dependencies": {"digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256": {"gx-pkg": sha_y}},
                    })),
                )
                adm_b = {
                    "schema": "gx.execution-manifest.admission/1",
                    "job_id": "gxj_race_B", "run_id": rid,
                    "owner": {"kind": "graph_node", "node_id": "node_B", "exec_key": ek},
                    "capability": {"id": "grid", "version": "1", "sha256": "0" * 64},
                    "inputs": [], "input_manifest": {"artifact_ref": in_man.artifact_ref, "sha256": in_man.sha256},
                    "parameters": {}, "runtime": {"python_executable": sys.executable},
                    "method_dependencies": {"package_content_digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256:gx-pkg": sha_x},
                }
                conn.execute(
                    "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256) VALUES('gxj_race_B',?,?)",
                    (ids.canonical_json(adm_b), ids.sha256_of_obj(adm_b)),
                )
                execution_manifest.complete(conn, "gxj_race_B")

                # Owner node_B is STILL RUNNING on graph (projection lagged one tick!); node_B4 is PENDING latecomer!
                spec_obj = {"capability": "grid@1", "inputs": []}
                req_b4 = {"run_id": rid, "capability_version": "grid@1", "parameters": {}, "input_manifest_ref": in_man.artifact_ref, "binding": {"v6_node_id": "node_B4"}}
                ident_b4 = {"version": 1, "capability": "grid@1", "manifest_sha256": "0" * 64, "roles": [], "parameters": {}, "runtime": {"python_executable": sys.executable}, "method_dependencies": {"package_content_sha256:gx-pkg": sha_x}}
                plan_b4 = ids.sha256_of_obj({"run": rid, "graph": graph_ver, "node": "node_B4", "spec": spec_obj})
                for nid, st, jid in (("node_B", "RUNNING", "gxj_race_B"), ("node_B4", "PENDING", None)):
                    conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,operation_key,status,spec_json,exec_key,job_id) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (nid, rid, br_id, graph_ver, dec_art.artifact_ref, f"op_{nid}", st, json.dumps(spec_obj), ek, jid),
                    )
                    conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (nid, rid, f"op_{nid}", plan_b4, ek, ids.canonical_json(ident_b4), ids.canonical_json(req_b4), ids.sha256_of_obj(req_b4)),
                    )
                conn.commit()

                # 1) _subscribe MUST REFUSE to bind latecomer node_B4 to already-conflicted physical Job B!
                node_b = v6_jobs._node(conn, rid, "node_B")
                node_b4 = v6_jobs._node(conn, rid, "node_B4")
                sub_res = v6_jobs._subscribe(conn, node_b4, {"node_id": "node_B", "job_id": "gxj_race_B", "reused_from": None}, spec_obj, req_b4, None)
                self.assertEqual(sub_res, "waiting")
                row_b4_after_sub = conn.execute("SELECT status, job_id FROM v6_nodes WHERE node_id='node_B4'").fetchone()
                self.assertEqual(row_b4_after_sub["status"], "PENDING")
                self.assertIsNone(row_b4_after_sub["job_id"])

                # 2) fence_admission MUST allow node_B4 to launch a brand-new physical Job B4 even while node_B is still RUNNING!
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                    "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                    "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at) "
                    "VALUES('gxj_race_B4',?,'grid','1','env','CREATED','idem_B4','{}','LOCAL',?,'{}','{}','NONE',30,'st4','res4','2026-12-14T00:00:02Z')",
                    (rid, in_man.artifact_ref),
                )
                conn.commit()
                v6_jobs.fence_admission(
                    conn, req_b4, ids.sha256_of_obj(req_b4), f"job:{rid}:op_node_B4", "gxj_race_B4",
                    {}, {"python_executable": sys.executable}, {"package_content_sha256:gx-pkg": sha_x}, {},
                )
                row_b4_final = conn.execute("SELECT status, job_id FROM v6_nodes WHERE node_id='node_B4'").fetchone()
                self.assertEqual(row_b4_final["status"], "RUNNING")
                self.assertEqual(row_b4_final["job_id"], "gxj_race_B4")
                self.assertNotEqual(row_b4_final["job_id"], "gxj_race_B")

    # ------------------------------------------------------------------
    # 8. Phase 5B.0: Runner cancel-before-probe & cancel-during-probe (0 Popen calls) + dynamic contract_schema
    # ------------------------------------------------------------------
    def test_08_runner_cancel_before_and_during_probe_prevents_popen_and_dynamic_contract_schema(self):
        from gx_core.jobs import runner as runner_mod
        from gx_core.p0.v6_method_context import MethodContext
        from gx_core.errors import SchemaInvalid

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Dynamic contract_schema discovery from contracts/*.schema.json
            with ResearchStudy(work / "study_schema") as study:
                ctx = MethodContext(study.conn, study.run_id, (), writable=False)
                s1 = ctx.contract_schema("science_io")
                self.assertEqual(s1["sha256"], EXPECTED_SCI_SCHEMA_SHA)
                s2 = ctx.contract_schema("v6_revision")
                self.assertTrue(Path(s2["path"]).is_file() and len(s2["sha256"]) == 64)
                for bad in ("../science_io", "science_io.schema", "nonexistent_contract", ""):
                    with self.assertRaises(SchemaInvalid):
                        ctx.contract_schema(bad)

            # Runner cancel-before-probe AND cancel-during-probe: 0 Popen calls, handles closed
            for scenario in ("before_probe", "during_probe"):
                jdir = work / f"job_{scenario}"
                out_dir = jdir / "out"
                out_dir.mkdir(parents=True)
                spec = {
                    "job_id": f"gxj_{scenario}",
                    "argv": [sys.executable, "-c", "print('should never run')"],
                    "cwd": str(jdir),
                    "env": {},
                    "out_dir": str(out_dir),
                    "stdout_path": str(jdir / "stdout.log"),
                    "stderr_path": str(jdir / "stderr.log"),
                    "timeout_seconds": 30,
                    "runtime_dependency_probe": {
                        "python_executable": sys.executable,
                        "packages": ["gx-bio-entity"],
                        "script_path": str(Path(pkg_digest.__file__).resolve()),
                        "digest_spec": pkg_digest.DIGEST_SPEC,
                    },
                }
                (jdir / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
                r = runner_mod.Runner(str(jdir))
                popen_calls = 0

                def _fake_popen(*a, **kw):
                    nonlocal popen_calls
                    popen_calls += 1
                    raise AssertionError("Popen must NEVER be invoked when cancelled before or during launch probe")

                stop_seq = (
                    [(runner_mod.RESULT_CANCELLED, "cancelled before probe")]
                    if scenario == "before_probe"
                    else [None, (runner_mod.RESULT_CANCELLED, "cancelled during probe")]
                )
                stop_iter = iter(stop_seq)
                probe_calls = 0

                def _fake_probe(_cfg):
                    nonlocal probe_calls
                    probe_calls += 1
                    return {"digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256": {"gx-bio-entity": "a" * 64}}

                with mock.patch.object(r, "stop_reason", side_effect=lambda: next(stop_iter, None)), \
                     mock.patch.object(r, "_observe_runtime_dependencies", side_effect=_fake_probe), \
                     mock.patch("subprocess.Popen", side_effect=_fake_popen):
                    res = r.run_tool(None)

                self.assertEqual(popen_calls, 0, scenario)
                self.assertEqual(res["result"], runner_mod.RESULT_CANCELLED, scenario)
                self.assertFalse(res.get("started", True), scenario)
                self.assertEqual(probe_calls, 0 if scenario == "before_probe" else 1, scenario)

    # ------------------------------------------------------------------
    # 9. Phase 5B.0: Publish-time `gx plugin verify` verifier closure gate (missing / mismatched / ambiguous)
    # ------------------------------------------------------------------
    def test_09_publish_time_plugin_verify_checks_declared_verifier_closure(self):
        from gx_core.plugins import cli as plugin_cli

        # Direct single-source check on all 4 Phase 5B unified plugins + 4 Step 9 Stage 2 v3-verified plugins
        all_new = [
            ("org.gx.macrocycle-stage1-filter", "1.7.0"),
            ("org.gx.model-af3", "1.3.0"),
            ("org.gx.model-protenix", "1.4.0"),
            ("org.gx.macrocycle-rfpeptides", "1.2.0"),
            ("org.gx.model-nacraft", "1.1.0"),
            ("org.gx.model-rfdpoly", "1.2.0"),
            ("org.gx.model-af3", "1.4.0"),
            ("org.gx.model-protenix", "1.5.0"),
        ]
        reg = plugin_loader.bootstrap(selected=all_new)
        self.assertEqual(reg.failures, {})
        for key in all_new:
            loaded = reg.get(*key)
            resolved, problems = plugin_cli._declared_verifiers(loaded, reg)
            self.assertEqual(problems, [], f"{key}: {problems}")
            self.assertTrue(len(resolved) >= 1, key)

        # Negative cases: missing verifier, digest mismatch, ambiguous registration
        from types import SimpleNamespace
        from gx_core.plugins.author_api import Contributions, VerifierContribution
        from gx_core.plugins.catalog import Pin

        def _dummy_eval(**kw):
            return {}

        good_pin = Pin("org.t.ver", "1.0.0", "1" * 64)
        dup_pin = Pin("org.t.ver2", "1.0.0", "2" * 64)
        own_pin = Pin("org.t.tool", "1.0.0", "3" * 64)

        def _mk_contrib(**kw):
            base = dict(workflows={}, tools={}, capabilities=(), goal_methods={}, goal_tools={}, research_modules={}, verifiers={})
            base.update(kw)
            return Contributions(**base)

        def _fake_loaded(declared_verifier, deps):
            bundle_bytes = json.dumps({
                "manifest": {
                    "capability_id": "t-cap",
                    "version": "1",
                    "applicable_domain": {"gx.method_contract/1": {"verifier": declared_verifier}},
                }
            }).encode("utf-8")
            return SimpleNamespace(
                pin=own_pin,
                manifest=SimpleNamespace(dependencies=[SimpleNamespace(id=p.id, version=p.version) for p in deps]),
                contributions=_mk_contrib(capabilities=("methods/t-cap.json",)),
                read_file=lambda _ref: bundle_bytes,
            )

        ver_pkg_1 = SimpleNamespace(
            pin=good_pin,
            manifest=SimpleNamespace(dependencies=()),
            contributions=_mk_contrib(verifiers={"org.t.v/1": VerifierContribution("org.t.v/1", "1", _dummy_eval)}),
        )
        ver_pkg_2 = SimpleNamespace(
            pin=dup_pin,
            manifest=SimpleNamespace(dependencies=()),
            contributions=_mk_contrib(verifiers={"org.t.v/1": VerifierContribution("org.t.v/1", "1", _dummy_eval)}),
        )

        # Missing
        lp_miss = _fake_loaded({"id": "org.t.missing/1"}, [good_pin])
        fake_reg = SimpleNamespace(plugins={own_pin: lp_miss, good_pin: ver_pkg_1})
        _, probs = plugin_cli._declared_verifiers(lp_miss, fake_reg)
        self.assertTrue(any("declared_verifier_missing" in p for p in probs), probs)

        # Digest mismatch
        lp_mis = _fake_loaded({"id": "org.t.v/1", "digest": "f" * 64}, [good_pin])
        fake_reg_mis = SimpleNamespace(plugins={own_pin: lp_mis, good_pin: ver_pkg_1})
        _, probs = plugin_cli._declared_verifiers(lp_mis, fake_reg_mis)
        self.assertTrue(any("verifier_digest_mismatch" in p for p in probs), probs)

        # Ambiguous
        lp_amb = _fake_loaded({"id": "org.t.v/1"}, [good_pin, dup_pin])
        fake_reg_amb = SimpleNamespace(plugins={own_pin: lp_amb, good_pin: ver_pkg_1, dup_pin: ver_pkg_2})
        _, probs = plugin_cli._declared_verifiers(lp_amb, fake_reg_amb)
        self.assertTrue(any("ambiguous_verifier_registration" in p for p in probs), probs)

    # ------------------------------------------------------------------
    # 10. Phase 5B: Static boundary gate (zero gx_struct_math, all pin bio-verifier@2.0.0, 14 legacy retired)
    # ------------------------------------------------------------------
    def test_10_phase5b_static_gate_zero_gx_struct_math_and_retirement_manifest(self):
        import ast

        phase5b_pkgs = [
            HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-stage1-filter/1.7.0",
            HARNESS_ROOT / "plugins/installed/org.gx.model-af3/1.3.0",
            HARNESS_ROOT / "plugins/installed/org.gx.model-protenix/1.4.0",
            HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-rfpeptides/1.2.0",
        ]
        bv2_sha = package_digest(BIO_VERIFIER_V2_DIR)
        for pkg in phase5b_pkgs:
            self.assertTrue(pkg.is_dir(), pkg)
            # Zero .pyc in plugin tree
            self.assertEqual(list(pkg.rglob("*.pyc")), [], f".pyc found in {pkg}")
            # Zero gx_struct_math imports anywhere in plugin
            for py in pkg.rglob("*.py"):
                tree = ast.parse(py.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for al in node.names:
                            self.assertFalse(al.name.startswith("gx_struct_math"), f"{py}: imports {al.name}")
                    elif isinstance(node, ast.ImportFrom):
                        self.assertFalse((node.module or "").startswith("gx_struct_math"), f"{py}: imports {node.module}")
            # Manifest pins org.gx.bio-verifier@2.0.0 exact SHA
            gxp = json.loads((pkg / "gx_plugin.json").read_text(encoding="utf-8"))
            self.assertIn({"id": "org.gx.bio-verifier", "version": "2.0.0"}, gxp.get("dependencies", []))
            for mf in (pkg / "methods").glob("*.json"):
                doc = json.loads(mf.read_text(encoding="utf-8"))["manifest"]
                vdecl = doc["applicable_domain"]["gx.method_contract/1"]["verifier"]
                self.assertEqual(vdecl["id"], "org.gx.bio.structure_verifier/2")
                self.assertEqual(vdecl["digest"], bv2_sha)

        # Verify retired duplicate legacy versions live in archived_plugins (not active plugins)
        wp = json.loads((HARNESS_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        active_paths = {row["path"] for row in wp["plugins"]}
        archived_paths = {row["path"] for row in wp["archived_plugins"]}
        retired = {
            "org.gx.macrocycle-stage1-filter/1.0.0",
            "org.gx.macrocycle-stage1-filter/1.1.0",
            "org.gx.macrocycle-stage1-filter/1.2.0",
            "org.gx.macrocycle-stage1-filter/1.2.1",
            "org.gx.macrocycle-stage1-filter/1.6.0",
            "org.gx.model-af3/1.1.0",
            "org.gx.model-protenix/1.1.0",
            "org.gx.model-protenix/1.3.0",
            "org.gx.model-protenix/1.3.1",
            "org.gx.model-protenix/1.3.2",
            "org.gx.model-protenix/1.3.3",
            "org.gx.model-protenix/1.3.4",
            "org.gx.macrocycle-rfpeptides/1.0.0",
            "org.gx.macrocycle-rfpeptides/1.1.0",
        }
        self.assertEqual(active_paths & retired, set())
        self.assertTrue(retired <= archived_paths)
        # Active plugins bootstrap cleanly with zero failures!
        all_active_keys = [tuple(row["path"].split("/", 1)) for row in wp["plugins"]]
        reg_all = plugin_loader.bootstrap(selected=all_active_keys)
        self.assertEqual(reg_all.failures, {})

    # ------------------------------------------------------------------
    # 11. Phase 5B: Real GX JobService E2E for macrocycle-stage1-filter@9 via org.gx.bio-verifier@2.0.0
    # ------------------------------------------------------------------
    def test_11_stage1_filter_v9_real_jobservice_e2e_positive_and_negative(self):
        controls_dir = HARNESS_ROOT / "var/science-data/cyclic-closure-controls"
        if not controls_dir.is_dir():
            self.skipTest(f"Requires mounted site control data at {controls_dir}")
        probe_iso = subprocess.run(
            [sys.executable, "-I", "-B", "-c", "import gx_bio_entity, gemmi, numpy"],
            capture_output=True, text=True, timeout=15,
        )
        if probe_iso.returncode != 0:
            self.skipTest(
                f"Requires PEP 660 gx-bio-entity installed in sys.executable ({sys.executable}) for isolated -I launch: "
                f"{probe_iso.stderr.strip()}"
            )
        from contextlib import closing
        from gx_core.jobs.workflow import submit_workflow_job
        from gx_core.p0.operator import local_context
        from gx_core import budgets
        from gx_core.p0 import schema as db_schema
        from gx_core.persistence import records, store as db_store

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cif_6ben = FIXTURES_DIR / "6ben" / "6BEN.cif"
            ts_6ben = json.loads((FIXTURES_DIR / "6ben" / "target-6ben.json").read_text(encoding="utf-8"))

            with closing(db_store.open_store(work / "state" / "gx.db")) as conn:
                db_schema.install(conn)
                ctx = local_context(conn)
                cap = "macrocycle-stage1-filter@9"
                provider = "org.gx.macrocycle-stage1-filter@1.7.0"
                catalog, binding = goal_plugins.for_start(ctx, [cap], [provider])
                budget = budgets.create_root(conn, run_id=None, actor=ctx.actor, profile_name="p0")
                with db_store.transaction(conn):
                    rid = records.create_run(
                        conn,
                        objective="Phase 5B Stage-1 E2E verification",
                        project_ref="phase5b-test",
                        actor=ctx.actor,
                        budget_ref=budget,
                        inputs={
                            "plugin_binding": {**binding, "kind": "plugin_fixture"},
                            "inputs": {"capability_catalog": catalog},
                        },
                    )
                    for st_name in ("AUDITING", "PLANNING", "ACTIVE"):
                        db_store.transition(conn, machine="run", subject_id=rid, to_state=st_name, actor=ctx.actor)

                arts = ArtifactService(conn)
                ts_art = arts.publish_bytes(
                    namespace=f"{rid}/inputs", rel_path="target-6ben.json", run_id=rid,
                    kind="target_spec", media_type="application/json",
                    data=ids.canonical_json(ts_6ben).encode("utf-8"), origin="INGEST",
                )
                ben_art = arts.publish_bytes(
                    namespace=f"{rid}/inputs", rel_path="6BEN.cif", run_id=rid,
                    kind="structure_cif", media_type="chemical/x-mmcif",
                    data=cif_6ben.read_bytes(), origin="INGEST",
                )

                # Build a negative broken-closure 6BEN mutant (pull last residue C away by 5A & drop connections)
                st_bad = gemmi.read_structure(str(cif_6ben))
                while len(st_bad) > 1:
                    del st_bad[1]
                st_bad.connections.clear()
                last_res = st_bad[0][0][-1]
                for atom in last_res:
                    if atom.name.strip() == "C":
                        atom.pos = gemmi.Position(atom.pos.x + 5.0, atom.pos.y + 5.0, atom.pos.z + 5.0)
                bad_cif = work / "6BEN_open.cif"
                st_bad.make_mmcif_document().write_file(str(bad_cif))
                bad_art = arts.publish_bytes(
                    namespace=f"{rid}/inputs", rel_path="6BEN_open.cif", run_id=rid,
                    kind="structure_cif", media_type="chemical/x-mmcif",
                    data=bad_cif.read_bytes(), origin="INGEST",
                )

                svc = JobService(conn)

                def _run_s1(struct_art, op_id):
                    j = submit_workflow_job(
                        conn,
                        run_id=rid,
                        operation_id=op_id,
                        family="phase5b-stage1",
                        capability=cap,
                        inputs={"structure": struct_art.artifact_ref, "target_spec": ts_art.artifact_ref},
                        parameters={"require_struct_conn": "false"},
                    )
                    done = svc.wait(j["job_id"])
                    while not done["terminal"]:
                        done = svc.wait(j["job_id"])
                    return done

                # Positive control: 6BEN (4 D-AA, closed head-to-tail 1.335 A)
                pos = _run_s1(ben_art, "pos_6ben")
                self.assertEqual(pos["status"], "SUCCEEDED", pos)
                pos_out_names = {o["output_name"]: o for o in pos["outputs"]}
                self.assertIn("passing-candidate.cif", pos_out_names)
                self.assertIn("assessed-candidate.cif", pos_out_names)
                pos_qc = arts.read_json(pos_out_names["stage1-qc.json"]["artifact_ref"])
                self.assertEqual(pos_qc["controls_passed"], 3)
                self.assertEqual(pos_qc["verdicts"]["overall_verdict"], "PROMOTABLE")
                self.assertEqual(pos_qc["chirality"]["d_aa_count"], 4)
                pos_man = execution_manifest.read_manifest(conn, pos["job_id"])
                # Uniform JobService provenance (Claude G-267 §4.2): BOTH admission method_dependencies
                # AND completion runtime_dependencies record exact gx-bio-entity gx.pkg_digest/1 SHA-256!
                adm_deps = pos_man["admission"].get("method_dependencies") or {}
                self.assertIn("package_content_sha256:gx-bio-entity", adm_deps, adm_deps)
                rt_deps = pos_man["completion"].get("runtime_dependencies") or {}
                self.assertEqual(
                    (rt_deps.get("package_content_sha256") or {}).get("gx-bio-entity"),
                    adm_deps["package_content_sha256:gx-bio-entity"],
                    rt_deps,
                )
                pos_ver = pos_man["completion"]["sci_verification_receipt"]
                self.assertEqual(pos_ver["verifier_id"], "org.gx.bio.structure_verifier/2")
                self.assertEqual(pos_ver["overall_scientific_verdict"], "VERIFIED", pos_ver)
                pos_rec = arts.read_json(pos_ver["artifact_ref"])
                self.assertTrue(pos_rec["schema_validation"]["valid"])
                self.assertEqual(len(pos_rec["consumption_eligibility"]), 1)
                self.assertEqual(pos_rec["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

                # Negative control: broken closure 6BEN -> REJECTED, NO passing-candidate.cif, CONTRADICTED by bio-verifier@2!
                neg = _run_s1(bad_art, "neg_open")
                self.assertEqual(neg["status"], "SUCCEEDED", neg)
                neg_out_names = {o["output_name"]: o for o in neg["outputs"]}
                self.assertNotIn("passing-candidate.cif", neg_out_names)
                self.assertIn("assessed-candidate.cif", neg_out_names)
                neg_qc = arts.read_json(neg_out_names["stage1-qc.json"]["artifact_ref"])
                self.assertEqual(neg_qc["verdicts"]["overall_verdict"], "REJECTED")
                neg_man = execution_manifest.read_manifest(conn, neg["job_id"])
                neg_ver = neg_man["completion"]["sci_verification_receipt"]
                self.assertEqual(neg_ver["overall_scientific_verdict"], "CONTRADICTED", neg_ver)
                neg_rec = arts.read_json(neg_ver["artifact_ref"])
                self.assertEqual(neg_rec["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_CONTRADICTED")

    # ------------------------------------------------------------------
    # 12. Phase 5B: AF3 multi-CCD GX_<COMP> HETATM polymer + _chem_comp parent resolution
    # ------------------------------------------------------------------
    def test_12_af3_multi_ccd_hetatm_userccd_parsed_as_polymer_preserving_d_aa(self):
        import gemmi

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Rewrite 6BEN model 1 as AF3-style multi-CCD HETATM (GX_DAR, GX_ALA, ...) with _chem_comp parent map + _struct_conn
            st = gemmi.read_structure(str(FIXTURES_DIR / "6ben" / "6BEN.cif"))
            while len(st) > 1:
                del st[1]
            orig_comps = [r.name.strip().upper() for r in st[0][0]]
            for res in st[0][0]:
                res.het_flag = "H"
                res.name = f"GX_{res.name.strip().upper()}"
            doc = st.make_mmcif_document()
            blk = doc.sole_block()
            # Append _chem_comp with mon_nstd_parent_comp_id just like AF3 userCCD output
            cc_loop = blk.init_loop("_chem_comp.", ["id", "mon_nstd_parent_comp_id"])
            for c in sorted(set(orig_comps)):
                cc_loop.add_row([f"GX_{c}", c])
            af3_like = work / "af3_6ben_like.cif"
            doc.write_file(str(af3_like))

            b = gbe.parse_structure(af3_like)
            polys = b.polymers()
            self.assertEqual(len(polys), 1)
            self.assertEqual(polys[0].polymer_type, "protein")
            self.assertEqual(list(polys[0].comp_ids), orig_comps)
            assessed = gbe.assess_complex(
                af3_like,
                reference_structure_path=FIXTURES_DIR / "6ben" / "6BEN.cif",
                binder_chains=[polys[0].auth_asym_id],
                chemistry="head_to_tail_amide",
            )
            self.assertEqual(assessed["closure"]["verdict"], "PASS", assessed["closure"])
            self.assertEqual(assessed["chirality"]["verdict"], "PASS", assessed["chirality"])
            self.assertEqual(assessed["chirality"]["d_aa_count"], 4)
            self.assertEqual(assessed["chirality"]["inverted_centers"], 0)
            self.assertEqual(assessed["chirality"]["proxy_residue_substitution_count"], 0)

    # ------------------------------------------------------------------
    # 13. Phase 5B.1: Single-row BACKBONE_ONLY_ELIGIBLE monotonic gate, ordered verified_versions chain,
    #     and declarative gx.method_contract/1.runtime_dependencies on v6 graph-node execution
    # ------------------------------------------------------------------
    def test_13_single_row_backbone_monotonic_and_ordered_chain_and_v6_graph_node_deps(self):
        from contextlib import closing
        from gx_core.p0 import consumption_gate, schema as db_schema, version_routing
        from gx_core.persistence import records, store as db_store
        from gx_core import budgets

        # (A) Single ordered verified_versions chain never drops previous default on upgrade
        decl_ptx = version_routing.family_declaration("protenix-20250630-macrocycle-cofold-eval")
        self.assertEqual(decl_ptx["verified_default"], "protenix-20250630-macrocycle-cofold-eval@7")
        self.assertIn("protenix-20250630-macrocycle-cofold-eval@5", decl_ptx["ordered_fallbacks"])
        scope_old = {
            "enabled": {"protenix-20250630-macrocycle-cofold-eval@5", "protenix-20250630-macrocycle-cofold-eval@4"},
            "selectable": set(), "disabled": set(), "is_banned": lambda _c: False,
        }
        res_old, _, ref_old, _ = version_routing.resolve_with_receipt("protenix-20250630-macrocycle-cofold-eval", scope_old)
        self.assertEqual((res_old, ref_old), ("protenix-20250630-macrocycle-cofold-eval@5", None))

        # (B) Single-row BACKBONE_ONLY_ELIGIBLE allows PURPOSE_BACKBONE, blocks PURPOSE_GENERAL,
        #     and a subsequent INELIGIBLE_CONTRADICTED on PURPOSE_GENERAL monotonically poisons BOTH!
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with closing(db_store.open_store(work / "state" / "gx.db")) as conn:
                db_schema.install(conn)
                consumption_gate.ensure_tables(conn)
                budget = budgets.create_root(conn, run_id=None, actor="ut", profile_name="p0")
                with db_store.transaction(conn):
                    rid = records.create_run(
                        conn, objective="single-row monotonic gate check", project_ref="p5b1",
                        actor="ut", budget_ref=budget, inputs={"inputs": {}},
                    )
                arts = ArtifactService(conn)
                struct_bytes = b"data_bb\n#\n"
                struct_art = arts.publish_bytes(
                    namespace=f"{rid}/out", rel_path="bb.cif", run_id=rid,
                    kind="mmcif_structure", media_type="chemical/x-mmcif", data=struct_bytes, origin="JOB_OUTPUT",
                )
                rec1_doc = {
                    "schema": "gx.sci_verification_receipt/1",
                    "overall_scientific_verdict": "VERIFIED",
                    "layer1_frozen_intent": {"evaluation_criteria_sha256": ""},
                    "consumption_eligibility": [{
                        "member_id": "m0",
                        "output_name": "bb.cif",
                        "structure_sha256": struct_art.sha256,
                        "downstream_purpose": "general_downstream",
                        "eligibility_status": "BACKBONE_ONLY_ELIGIBLE",
                        "reason": "eligible_for_backbone_downstream_pre_closure",
                        "verified_dimensions": ["schema", "coordinates", "entities"],
                        "missing_dimensions": [],
                    }],
                }
                r1_art = arts.publish_bytes(
                    namespace=f"{rid}/rec", rel_path="r1.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(rec1_doc).encode("utf-8"), origin="INGEST",
                )
                with db_store.transaction(conn):
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id="job_gen_1", capability="rfpeptides-macrocycle-design@3",
                        receipt_artifact_ref=r1_art.artifact_ref, receipt_sha256=r1_art.sha256,
                        receipt_doc=rec1_doc,
                        published_by_name={"bb.cif": {"artifact_ref": struct_art.artifact_ref, "sha256": struct_art.sha256, "run_id": rid}},
                        settlement_event_id=10,
                    )
                # Backbone consumer ALLOWED via single-row BACKBONE_ONLY_ELIGIBLE
                bb_res = consumption_gate.check_artifact_consumable(
                    conn, rid, struct_art.artifact_ref,
                    consumer_capability="mpnn-sequence-design@3",
                    consumption_path="direct_artifact_ref",
                    explicit_purpose=consumption_gate.PURPOSE_BACKBONE,
                )
                self.assertTrue(bb_res["eligible"], bb_res)
                # General consumer BLOCKED
                with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                    consumption_gate.check_artifact_consumable(
                        conn, rid, struct_art.artifact_ref,
                        consumer_capability="af3-macrocycle-cofold-eval@3",
                        consumption_path="direct_artifact_ref",
                        explicit_purpose=consumption_gate.PURPOSE_GENERAL,
                    )
                # Later contradiction on the SAME single chain poisons BOTH general AND backbone!
                rec2_doc = {
                    "schema": "gx.sci_verification_receipt/1",
                    "overall_scientific_verdict": "CONTRADICTED",
                    "layer1_frozen_intent": {"evaluation_criteria_sha256": ""},
                    "consumption_eligibility": [{
                        "member_id": "m0",
                        "output_name": "bb.cif",
                        "structure_sha256": struct_art.sha256,
                        "downstream_purpose": "general_downstream",
                        "eligibility_status": "INELIGIBLE_CONTRADICTED",
                        "reason": "later_chiral_refutation",
                        "verified_dimensions": [],
                        "missing_dimensions": [],
                    }],
                }
                r2_art = arts.publish_bytes(
                    namespace=f"{rid}/rec", rel_path="r2.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(rec2_doc).encode("utf-8"), origin="INGEST",
                )
                with db_store.transaction(conn):
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id="job_rev_2", capability="macrocycle-stage1-filter@9",
                        receipt_artifact_ref=r2_art.artifact_ref, receipt_sha256=r2_art.sha256,
                        receipt_doc=rec2_doc,
                        published_by_name={"bb.cif": {"artifact_ref": struct_art.artifact_ref, "sha256": struct_art.sha256, "run_id": rid}},
                        settlement_event_id=20,
                    )
                for p_use in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as err:
                        consumption_gate.check_artifact_consumable(
                            conn, rid, struct_art.artifact_ref,
                            consumer_capability="mpnn-sequence-design@3",
                            consumption_path="direct_artifact_ref",
                            explicit_purpose=p_use,
                        )
                    self.assertEqual(err.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")

        # (C) Declarative gx.method_contract/1.runtime_dependencies verified on all 4 Phase 5B manifests
        from gx_core.capabilities.contract import manifest_runtime_dependencies_decl
        for rel in (
            "org.gx.macrocycle-stage1-filter/1.7.0",
            "org.gx.model-af3/1.3.0",
            "org.gx.model-protenix/1.4.0",
            "org.gx.macrocycle-rfpeptides/1.2.0",
        ):
            for mf in (HARNESS_ROOT / "plugins/installed" / rel / "methods").glob("*.json"):
                decl = manifest_runtime_dependencies_decl(json.loads(mf.read_text(encoding="utf-8"))["manifest"])
                self.assertIsNotNone(decl, mf)
                self.assertIn("gx-bio-entity", decl["content_digest_packages"])

    # 14. Phase 5B.2 (Codex G-268 + Claude G-269): per-key monotonic backbone gate,
    #     host-owned dependency digest namespace, and ordered version_routing fallback + strict mixed reject.
    def test_14_codex_r07_claude_r06_monotonic_backbone_host_deps_and_ordered_chain(self):
        from unittest.mock import patch
        from gx_core.capabilities import contract as contract_mod
        from gx_core.capabilities import pkg_digest
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import consumption_gate, upgrade_flags, v6_method_context, version_routing
        from gx_core.persistence import store
        from gx_core.plugins import goal as goal_mod
        from tests.test_phase1_commit1c import _seed_run

        # (A) Ordered version_routing: strict mixed reject, legacy-in-explicit order, disabled higher version
        with self.assertRaises(ValueError):
            version_routing._normalize_family({
                "verified_versions": ["sig@4", "sig@3"],
                "verified_default_version": "sig@4",
            })

        with tempfile.TemporaryDirectory(prefix="gx-p5b2-vr-") as td:
            conn = store.open_store(Path(td) / "gx.db")
            self.addCleanup(conn.close)
            rid = "gxr_p5b2_vr"
            _seed_run(conn, rid)
            scope = {
                "enabled": {"sig@3", "sig@2"},
                "selectable": set(),
                "disabled": set(),
                "is_banned": lambda _c: False,
                "unavailable": set(),
                "pi_method_groups": None,
            }
            for fam_override in (
                {
                    "sig": {
                        "compatibility_confirmed": True,
                        "verified_default_version": "sig@4",
                        "verified_fallback_versions": ["sig@3", "sig@2"],
                        "legacy_verified_version": "sig@3",
                    }
                },
                {
                    "sig": {
                        "compatibility_confirmed": True,
                        "verified_versions": ["sig@4", "sig@3", "sig@2"],
                        "legacy_verified_version": "sig@3",
                    }
                },
            ):
                resolved, _, err, rec = version_routing.resolve_with_receipt(
                    "sig", scope, conn=conn, run_id=rid,
                    routing_overrides=fam_override,
                    flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
                )
                self.assertIsNone(err)
                self.assertEqual(resolved, "sig@3")
                self.assertEqual(rec["resolution_source"], "verified_default_route")

            # Disabled higher version @4 must NOT trigger default_when_flag_off="@4" for {@3, @2}
            scope_disabled = {
                "enabled": {"sig@4", "sig@3", "sig@2"},
                "selectable": set(),
                "disabled": {"sig@4"},
                "is_banned": lambda _c: False,
                "unavailable": set(),
                "pi_method_groups": None,
            }
            resolved_off, cands_off, err_off, _ = version_routing.resolve_with_receipt(
                "sig", scope_disabled, conn=conn, run_id=rid,
                routing_overrides={
                    "sig": {
                        "compatibility_confirmed": True,
                        "verified_versions": ["sig@4", "sig@3", "sig@2"],
                        "default_when_flag_off": "sig@4",
                    }
                },
                flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: False},
            )
            self.assertIsNone(resolved_off)
            self.assertEqual(err_off, "selection_required")
            self.assertEqual(sorted(cands_off), ["sig@2", "sig@3"])

        # (B) Per-key monotonic backbone gate across BOTH event orders, mixed cohort, and no positive cross-purpose grant
        with tempfile.TemporaryDirectory(prefix="gx-p5b2-gate-") as td:
            conn = store.open_store(Path(td) / "gx.db")
            self.addCleanup(conn.close)
            rid = "gxr_p5b2_gate"
            _seed_run(conn, rid)
            consumption_gate.ensure_tables(conn)

            def _ins(mid, ssha, purpose, status, ev, art_ref="gxa_art1"):
                conn.execute(
                    """
                    INSERT INTO p0_consumption_eligibility_log
                    (run_id, member_id, structure_sha256, downstream_purpose, job_id, artifact_ref,
                     cohort_artifact_ref, output_name, eligibility_status, reason, receipt_artifact_ref,
                     receipt_sha256, recorded_at, settlement_event_id, criteria_sha256,
                     verified_dimensions_json, missing_dimensions_json, member_entity_sha256)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        rid, mid, ssha, purpose, f"job_{ev}", art_ref,
                        art_ref, "cand.cif", status, f"r_{ev}", None,
                        f"{ev:064x}", f"2026-12-14T00:00:{ev:02d}Z", ev, "crit1",
                        "[]", "[]", "",
                    ),
                )

            with store.transaction(conn, transaction_owner="test", operation="p5b2_gate", run_id=rid):
                # Order 1: Event 1 B=ELIGIBLE, Event 2 G=INELIGIBLE_CONTRADICTED
                _ins("m_order1", "a" * 64, consumption_gate.PURPOSE_BACKBONE, "ELIGIBLE", 1, "gxa_o1")
                _ins("m_order1", "a" * 64, consumption_gate.PURPOSE_GENERAL, "INELIGIBLE_CONTRADICTED", 2, "gxa_o1")
                # Order 2 (reverse): Event 1 G=INELIGIBLE_CONTRADICTED, Event 2 B=ELIGIBLE
                _ins("m_order2", "b" * 64, consumption_gate.PURPOSE_GENERAL, "INELIGIBLE_CONTRADICTED", 1, "gxa_o2")
                _ins("m_order2", "b" * 64, consumption_gate.PURPOSE_BACKBONE, "ELIGIBLE", 2, "gxa_o2")
                # Mixed cohort: m_mix1 has G+B, m_mix2 has G only; m_nopos has G=ELIGIBLE + explicit B=INELIGIBLE_UNASSESSED
                _ins("m_mix1", "c" * 64, consumption_gate.PURPOSE_GENERAL, "ELIGIBLE", 1, "gxa_mix")
                _ins("m_mix1", "c" * 64, consumption_gate.PURPOSE_BACKBONE, "ELIGIBLE", 2, "gxa_mix")
                _ins("m_mix2", "d" * 64, consumption_gate.PURPOSE_GENERAL, "ELIGIBLE", 1, "gxa_mix")
                _ins("m_nopos", "e" * 64, consumption_gate.PURPOSE_GENERAL, "ELIGIBLE", 1, "gxa_mix")
                _ins("m_nopos", "e" * 64, consumption_gate.PURPOSE_BACKBONE, "INELIGIBLE_UNASSESSED", 2, "gxa_mix")

            # Historical Event 1 on Order 1 remains ELIGIBLE
            o1_ev1 = consumption_gate._query_eligibility_rows(
                conn, rid, artifact_ref="gxa_o1", purpose=consumption_gate.PURPOSE_BACKBONE, through_event=1,
            )
            self.assertEqual([r["eligibility_status"] for r in o1_ev1], ["ELIGIBLE"])
            # Event 2 and latest on Order 1 BOTH return INELIGIBLE_CONTRADICTED
            for te in (2, None):
                o1_now = consumption_gate._query_eligibility_rows(
                    conn, rid, artifact_ref="gxa_o1", purpose=consumption_gate.PURPOSE_BACKBONE, through_event=te,
                )
                self.assertEqual([r["eligibility_status"] for r in o1_now], ["INELIGIBLE_CONTRADICTED"])
            # Reverse order (G refutation then B grant) STILL returns INELIGIBLE_CONTRADICTED
            for te in (2, None):
                o2_now = consumption_gate._query_eligibility_rows(
                    conn, rid, artifact_ref="gxa_o2", purpose=consumption_gate.PURPOSE_BACKBONE, through_event=te,
                )
                self.assertEqual([r["eligibility_status"] for r in o2_now], ["INELIGIBLE_CONTRADICTED"])
            # Mixed cohort preserves general-only member m_mix2 AND does NOT inherit positive G grant onto m_nopos
            mix_rows = {
                r["member_id"]: r["eligibility_status"]
                for r in consumption_gate._query_eligibility_rows(
                    conn, rid, artifact_ref="gxa_mix", purpose=consumption_gate.PURPOSE_BACKBONE,
                )
            }
            self.assertEqual(mix_rows, {
                "m_mix1": "ELIGIBLE",
                "m_mix2": "ELIGIBLE",
                "m_nopos": "INELIGIBLE_UNASSESSED",
            })

            # Mixed legacy-table + new-log monotonicity (Codex G-270 §1):
            # (1) Pre-log legacy B=INELIGIBLE_CONTRADICTED + new log G=ELIGIBLE -> latest B MUST stay BLOCKED!
            # (2) Reverse: pre-log legacy G=INELIGIBLE_CONTRADICTED + new log B=ELIGIBLE -> latest B & G MUST stay BLOCKED!
            # (3) Clean new log G=ELIGIBLE (no legacy refutation) -> latest B ALLOWED!
            # (4) Strict historical cursor (`through_event=1`) never reads legacy table & is unchanged by later writes!
            arts_g = ArtifactService(conn)
            for tag, leg_purpose, log_purpose, should_block in (
                ("leg_b_log_g", consumption_gate.PURPOSE_BACKBONE, consumption_gate.PURPOSE_GENERAL, True),
                ("leg_g_log_b", consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE, True),
                ("clean_log_g", None, consumption_gate.PURPOSE_GENERAL, False),
            ):
                ex_art = arts_g.publish_bytes(
                    namespace=f"{rid}/{tag}", rel_path="example.json", run_id=rid,
                    kind="mmcif_structure", media_type="application/json",
                    data=f'{{"case": "{tag}"}}\n'.encode("utf-8"), origin="JOB_OUTPUT",
                )
                if leg_purpose is not None:
                    with store.transaction(conn, transaction_owner="test", operation=f"leg_{tag}", run_id=rid):
                        conn.execute(
                            """
                            INSERT INTO p0_consumption_eligibility
                            (run_id, member_id, structure_sha256, downstream_purpose, job_id, artifact_ref,
                             cohort_artifact_ref, output_name, eligibility_status, reason, receipt_artifact_ref,
                             receipt_sha256, recorded_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                rid, "m", ex_art.sha256, leg_purpose, f"legacy_{tag}", ex_art.artifact_ref,
                                ex_art.artifact_ref, "example.json", "INELIGIBLE_CONTRADICTED", "legacy_refutation",
                                None, "9" * 64, "2026-01-01T00:00:00Z",
                            ),
                        )
                    # Before new log write, legacy refutation blocks backbone consumption
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as pre_err:
                        consumption_gate.check_artifact_consumable(
                            conn, rid, ex_art.artifact_ref,
                            consumer_capability="neutral@1",
                            consumption_path="named_port",
                            explicit_purpose=consumption_gate.PURPOSE_BACKBONE,
                        )
                    self.assertEqual(pre_err.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")

                rec_doc = {
                    "schema": "gx.sci_verification_receipt/1",
                    "overall_scientific_verdict": "VERIFIED",
                    "layer1_frozen_intent": {"evaluation_criteria_sha256": ""},
                    "consumption_eligibility": [{
                        "member_id": "m",
                        "output_name": "example.json",
                        "structure_sha256": ex_art.sha256,
                        "downstream_purpose": log_purpose,
                        "eligibility_status": "ELIGIBLE",
                        "reason": "later_grant",
                        "verified_dimensions": ["schema"],
                        "missing_dimensions": [],
                    }],
                }
                rec_art = arts_g.publish_bytes(
                    namespace=f"{rid}/{tag}", rel_path="rec.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(rec_doc).encode("utf-8"), origin="INGEST",
                )
                with store.transaction(conn, transaction_owner="test", operation=f"log_{tag}", run_id=rid):
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id=f"job_{tag}_ev2", capability="neutral@1",
                        receipt_artifact_ref=rec_art.artifact_ref, receipt_sha256=rec_art.sha256,
                        receipt_doc=rec_doc,
                        published_by_name={"example.json": {"artifact_ref": ex_art.artifact_ref, "sha256": ex_art.sha256, "run_id": rid}},
                        settlement_event_id=2,
                    )
                if should_block:
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as post_err:
                        consumption_gate.check_artifact_consumable(
                            conn, rid, ex_art.artifact_ref,
                            consumer_capability="neutral@1",
                            consumption_path="named_port",
                            explicit_purpose=consumption_gate.PURPOSE_BACKBONE,
                        )
                    self.assertEqual(post_err.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")
                else:
                    ok_res = consumption_gate.check_artifact_consumable(
                        conn, rid, ex_art.artifact_ref,
                        consumer_capability="neutral@1",
                        consumption_path="named_port",
                        explicit_purpose=consumption_gate.PURPOSE_BACKBONE,
                    )
                    self.assertTrue(ok_res["eligible"] and ok_res["checked"])

            # Strict historical cursor (`through_event=1`) unchanged by event 2 write and ignores legacy table
            cur_art = arts_g.publish_bytes(
                namespace=f"{rid}/cur", rel_path="cur.json", run_id=rid,
                kind="mmcif_structure", media_type="application/json", data=b'{"case":"cur"}\n', origin="JOB_OUTPUT",
            )
            with store.transaction(conn, transaction_owner="test", operation="cur_ev1", run_id=rid):
                conn.execute(
                    """
                    INSERT INTO p0_consumption_eligibility
                    (run_id, member_id, structure_sha256, downstream_purpose, job_id, artifact_ref,
                     cohort_artifact_ref, output_name, eligibility_status, reason, receipt_artifact_ref,
                     receipt_sha256, recorded_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        rid, "m", cur_art.sha256, consumption_gate.PURPOSE_BACKBONE, "legacy_cur",
                        cur_art.artifact_ref, cur_art.artifact_ref, "cur.json", "INELIGIBLE_CONTRADICTED",
                        "legacy_ref", None, "8" * 64, "2026-01-01T00:00:00Z",
                    ),
                )
                _ins("m", cur_art.sha256, consumption_gate.PURPOSE_BACKBONE, "ELIGIBLE", 1, cur_art.artifact_ref)
            cur_before = consumption_gate._query_eligibility_rows(
                conn, rid, artifact_ref=cur_art.artifact_ref, purpose=consumption_gate.PURPOSE_BACKBONE, through_event=1,
            )
            with store.transaction(conn, transaction_owner="test", operation="cur_ev2", run_id=rid):
                _ins("m", cur_art.sha256, consumption_gate.PURPOSE_GENERAL, "INELIGIBLE_CONTRADICTED", 2, cur_art.artifact_ref)
            cur_after = consumption_gate._query_eligibility_rows(
                conn, rid, artifact_ref=cur_art.artifact_ref, purpose=consumption_gate.PURPOSE_BACKBONE, through_event=1,
            )
            self.assertEqual([r["eligibility_status"] for r in cur_before], ["ELIGIBLE"])
            self.assertEqual(cur_before, cur_after)

            # Fresh-DB dual-write isolation (Codex G-271 §1): modern refutation under a different
            # member_entity_sha256 or criteria_sha256 MUST NOT bleed across via p0_consumption_eligibility!
            for iso_tag, ent_a, crit_a, ent_b, crit_b, expect_block in (
                ("same_ent_same_crit", "e1" * 32, "c1" * 32, "e1" * 32, "c1" * 32, True),
                ("diff_entity_only", "e1" * 32, "c1" * 32, "e2" * 32, "c1" * 32, False),
                ("diff_criteria_only", "e1" * 32, "c1" * 32, "e1" * 32, "c2" * 32, False),
            ):
                shared_bytes = f'{{"iso":"{iso_tag}"}}\n'.encode("utf-8")
                art_a = arts_g.publish_bytes(
                    namespace=f"{rid}/{iso_tag}/a", rel_path="example.json", run_id=rid,
                    kind="mmcif_structure", media_type="application/json", data=shared_bytes, origin="JOB_OUTPUT",
                )
                art_b = arts_g.publish_bytes(
                    namespace=f"{rid}/{iso_tag}/b", rel_path="example.json", run_id=rid,
                    kind="mmcif_structure", media_type="application/json", data=shared_bytes, origin="JOB_OUTPUT",
                )
                rec_a = {
                    "schema": "gx.sci_verification_receipt/1",
                    "overall_scientific_verdict": "CONTRADICTED",
                    "layer1_frozen_intent": {"evaluation_criteria_sha256": crit_a},
                    "consumption_eligibility": [{
                        "member_id": "m",
                        "output_name": "example.json",
                        "structure_sha256": art_a.sha256,
                        "member_entity_sha256": ent_a,
                        "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                        "eligibility_status": "INELIGIBLE_CONTRADICTED",
                        "reason": "other_scope_refutation",
                        "verified_dimensions": [],
                        "missing_dimensions": [],
                    }],
                }
                rec_b = {
                    "schema": "gx.sci_verification_receipt/1",
                    "overall_scientific_verdict": "VERIFIED",
                    "layer1_frozen_intent": {"evaluation_criteria_sha256": crit_b},
                    "consumption_eligibility": [{
                        "member_id": "m",
                        "output_name": "example.json",
                        "structure_sha256": art_b.sha256,
                        "member_entity_sha256": ent_b,
                        "downstream_purpose": consumption_gate.PURPOSE_GENERAL,
                        "eligibility_status": "ELIGIBLE",
                        "reason": "verified_ok",
                        "verified_dimensions": ["schema"],
                        "missing_dimensions": [],
                    }],
                }
                ra_art = arts_g.publish_bytes(
                    namespace=f"{rid}/{iso_tag}/a", rel_path="ra.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(rec_a).encode("utf-8"), origin="INGEST",
                )
                rb_art = arts_g.publish_bytes(
                    namespace=f"{rid}/{iso_tag}/b", rel_path="rb.json", run_id=rid,
                    kind="sci_verification_receipt", media_type="application/json",
                    data=ids.canonical_json(rec_b).encode("utf-8"), origin="INGEST",
                )
                with store.transaction(conn, transaction_owner="test", operation=f"iso_{iso_tag}", run_id=rid):
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id=f"job_{iso_tag}_a", capability="neutral@1",
                        receipt_artifact_ref=ra_art.artifact_ref, receipt_sha256=ra_art.sha256,
                        receipt_doc=rec_a,
                        published_by_name={"example.json": {"artifact_ref": art_a.artifact_ref, "sha256": art_a.sha256, "run_id": rid}},
                        settlement_event_id=1,
                    )
                    consumption_gate.record_receipt_and_eligibility(
                        conn, run_id=rid, job_id=f"job_{iso_tag}_b", capability="neutral@1",
                        receipt_artifact_ref=rb_art.artifact_ref, receipt_sha256=rb_art.sha256,
                        receipt_doc=rec_b,
                        published_by_name={"example.json": {"artifact_ref": art_b.artifact_ref, "sha256": art_b.sha256, "run_id": rid}},
                        settlement_event_id=2,
                    )
                for q_purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    for q_te in (None, 2):
                        if expect_block:
                            with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                                consumption_gate.check_artifact_consumable(
                                    conn, rid, art_b.artifact_ref,
                                    consumer_capability="neutral@1",
                                    consumption_path="named_port",
                                    explicit_purpose=q_purpose,
                                    through_event=q_te,
                                )
                        else:
                            res_iso = consumption_gate.check_artifact_consumable(
                                conn, rid, art_b.artifact_ref,
                                consumer_capability="neutral@1",
                                consumption_path="named_port",
                                explicit_purpose=q_purpose,
                                through_event=q_te,
                            )
                            self.assertTrue(res_iso["eligible"] and res_iso["checked"], (iso_tag, q_purpose, q_te, res_iso))

        # (C) Host-owned dependency digest namespace: reserved key rejection, same-value dedupe, conflict error
        bad_manifest = {
            "entry": {"argv_template": ["{python}", "{entry_script}"]},
            "applicable_domain": {
                "gx.method_contract/1": {
                    "runtime_dependencies": {
                        "requirements": {"typing_extensions": "*"},
                        "content_digest_packages": ["typing_extensions"],
                        "source_digest_key": "package_content_digest_spec",
                    }
                }
            },
        }
        errs = contract_mod.method_contract_problems(bad_manifest)
        self.assertTrue(any("reserved" in e for e in errs), errs)

        ok_manifest = {
            "applicable_domain": {
                "gx.method_contract/1": {
                    "runtime_dependencies": {
                        "requirements": {"typing_extensions": "*"},
                        "content_digest_packages": ["typing_extensions"],
                    }
                }
            }
        }
        with tempfile.TemporaryDirectory(prefix="gx-p5b2-deps-") as td:
            conn = store.open_store(Path(td) / "gx.db")
            self.addCleanup(conn.close)
            rid = "gxr_p5b2_deps"
            _seed_run(conn, rid)

            class _FakeMethod:
                def __init__(self, cb):
                    self.dependencies = cb

            # 1) Normal + supplementing extra key
            with patch.object(goal_mod, "method", return_value=_FakeMethod(lambda cap, exe, probe: {"extra_fact": "v1"})):
                deps_ok = v6_method_context.dependencies(conn, rid, "fake@1", sys.executable, manifest=ok_manifest)
            self.assertEqual(deps_ok["extra_fact"], "v1")
            te_dig = deps_ok["package_content_sha256:typing_extensions"]
            self.assertEqual(len(te_dig), 64)
            # Verify runtime_dependency_conflict catches digest drift with host-owned spec
            conflict = pkg_digest.runtime_dependency_conflict(
                {"method_dependencies": {**deps_ok, "package_content_digest_spec": pkg_digest.DIGEST_SPEC}},
                {
                    "runtime_dependencies": {
                        "digest_spec": pkg_digest.DIGEST_SPEC,
                        "at_launch": {"package_content_sha256": {"typing_extensions": "0" * 64}},
                        "at_finish": {"package_content_sha256": {"typing_extensions": "0" * 64}},
                    }
                },
            )
            self.assertIsNotNone(conflict)

            # 2) Same key + same value deduplicates cleanly
            with patch.object(goal_mod, "method", return_value=_FakeMethod(
                lambda cap, exe, probe: {"package_content_sha256:typing_extensions": te_dig}
            )):
                deps_same = v6_method_context.dependencies(conn, rid, "fake@1", sys.executable, manifest=ok_manifest)
            self.assertEqual(deps_same["package_content_sha256:typing_extensions"], te_dig)

            # 3) Callback trying to empty or forge a host-owned digest raises SchemaInvalid
            for bad_cb in (
                lambda cap, exe, probe: {"package_content_sha256:typing_extensions": ""},
                lambda cap, exe, probe: {"package_content_sha256:typing_extensions": "f" * 64},
                lambda cap, exe, probe: {"package_content_digest_spec": "custom/0"},
                lambda cap, exe, probe: {"typing_extensions": "0.0.0-fake"},
            ):
                with patch.object(goal_mod, "method", return_value=_FakeMethod(bad_cb)):
                    with self.assertRaises(SchemaInvalid):
                        v6_method_context.dependencies(conn, rid, "fake@1", sys.executable, manifest=ok_manifest)

            # 3b) Foreign-interpreter probe in legacy callback cannot smuggle another env's digest into job identity,
            #     including two venv/base entry paths sharing the same underlying binary (Codex G-271 §2),
            #     and binary-only env (`executable=None`) with Python runtime_dependencies raises SchemaInvalid!
            for foreign_job_exe in ("/usr/bin/python3", "/opt/conda/bin/python"):
                if Path(foreign_job_exe).is_file() and os.path.abspath(foreign_job_exe) != os.path.abspath(sys.executable):
                    def _foreign_probe_cb(cap, exe, probe):
                        return probe(sys.executable, {"typing_extensions": "*"}, content_digest_packages=["typing_extensions"])
                    with patch.object(goal_mod, "method", return_value=_FakeMethod(_foreign_probe_cb)):
                        with self.assertRaises(SchemaInvalid):
                            v6_method_context.dependencies(conn, rid, "fake@1", foreign_job_exe, manifest={})
            if Path("/opt/conda/bin/python").is_file() and os.path.abspath("/opt/conda/bin/python") != os.path.abspath(sys.executable):
                # Reverse direction: job uses venv sys.executable, callback probes /opt/conda/bin/python (same realpath!)
                def _conda_probe_cb(cap, exe, probe):
                    return probe("/opt/conda/bin/python", {"typing_extensions": "*"}, content_digest_packages=["typing_extensions"])
                with patch.object(goal_mod, "method", return_value=_FakeMethod(_conda_probe_cb)):
                    with self.assertRaises(SchemaInvalid):
                        v6_method_context.dependencies(conn, rid, "fake@1", sys.executable, manifest={})
            with self.assertRaises(SchemaInvalid):
                v6_method_context.dependencies(conn, rid, "fake@1", None, manifest=ok_manifest)

            # 4) Verify BOTH graph-node (`v6_jobs.method_identity`) AND direct `JobService` (`submit_workflow_job`)
            #    enforce all 4 cases (normal, reserved key conflict, same-value dedupe, conflicting value)
            from gx_core import budgets as budgets_mod
            from gx_core.capabilities import registry as reg_mod
            from gx_core.jobs import JobService
            from gx_core.jobs.workflow import submit_workflow_job
            from gx_core.p0 import manifest as p0_manifest, schema as p0_schema, v6_jobs
            from gx_core.p0.operator import local_context
            from gx_core.persistence import records as rec_mod
            from gx_core.plugins import goal as goal_plugins

            p0_schema.install(conn)
            ctx_p = local_context(conn)
            real_cap = "macrocycle-stage1-filter@9"
            real_prov = "org.gx.macrocycle-stage1-filter@1.7.0"
            cat_p, bind_p = goal_plugins.for_start(ctx_p, [real_cap], [real_prov])
            b_ref = budgets_mod.create_root(conn, run_id=None, actor=ctx_p.actor, profile_name="p0")
            with store.transaction(conn):
                rid2 = rec_mod.create_run(
                    conn,
                    objective="p5b2 dual-entry dependency ownership check",
                    project_ref="p5b2-test",
                    actor=ctx_p.actor,
                    budget_ref=b_ref,
                    inputs={"plugin_binding": {**bind_p, "kind": "plugin_fixture"}, "inputs": {"capability_catalog": cat_p}},
                )
                for st_name in ("AUDITING", "PLANNING", "ACTIVE"):
                    store.transition(conn, machine="run", subject_id=rid2, to_state=st_name, actor=ctx_p.actor)

            method_rec = reg_mod.candidate(conn, real_cap)
            arts2 = ArtifactService(conn)
            a_cif = arts2.publish_bytes(
                namespace=f"{rid2}/in", rel_path="a.cif", run_id=rid2,
                kind="mmcif_structure", media_type="chemical/x-mmcif", data=b"data_x\n#\n", origin="INGEST",
            )
            a_ts = arts2.publish_bytes(
                namespace=f"{rid2}/in", rel_path="ts.json", run_id=rid2,
                kind="target_spec", media_type="application/json",
                data=b'{"schema":"gx.target_spec/2","screening":{"decision":"permitted"}}\n', origin="INGEST",
            )

            def _graph_identity(cb):
                with patch.object(goal_mod, "method", return_value=_FakeMethod(cb)):
                    return v6_jobs.method_identity(conn, rid2, real_cap, method_rec, [], {})

            def _submit_direct(cb, op_suffix):
                svc = JobService(conn)
                with patch.object(goal_mod, "method", return_value=_FakeMethod(cb)):
                    res = submit_workflow_job(
                        conn,
                        run_id=rid2,
                        operation_id=f"p5b2_direct_{op_suffix}",
                        family="p5b2-test",
                        capability=real_cap,
                        inputs={"structure": a_cif.artifact_ref, "target_spec": a_ts.artifact_ref},
                        parameters={"require_struct_conn": "false"},
                    )
                done = svc.wait(res["job_id"])
                while not done["terminal"]:
                    done = svc.wait(res["job_id"])
                return res

            # Only run the live real-cap dual-entry block if gx-bio-entity is installed in isolated -I interpreter
            probe_iso = subprocess.run(
                [sys.executable, "-I", "-B", "-c", "import gx_bio_entity, gemmi, numpy"],
                capture_output=True, text=True, timeout=15,
            )
            if probe_iso.returncode == 0:
                # Case 4a: Normal + extra fact on BOTH entry points
                cb_normal = lambda cap, exe, probe: {"extra_fact": "v1"}
                gid_norm = _graph_identity(cb_normal)
                gbe_dig = gid_norm["method_dependencies"]["package_content_sha256:gx-bio-entity"]
                self.assertEqual(len(gbe_dig), 64)
                self.assertNotIn("package_content_digest_spec", gid_norm["method_dependencies"])
                j_norm = _submit_direct(cb_normal, "norm")
                man_norm = p0_manifest.read_manifest(conn, j_norm["job_id"])
                adm_norm = man_norm["admission"]["method_dependencies"]
                self.assertEqual(adm_norm["package_content_sha256:gx-bio-entity"], gbe_dig)
                self.assertEqual(adm_norm["package_content_digest_spec"], pkg_digest.DIGEST_SPEC)
                self.assertEqual(adm_norm["extra_fact"], "v1")
                self.assertIsNotNone(
                    pkg_digest.runtime_dependency_conflict(
                        man_norm["admission"],
                        {
                            "runtime_dependencies": {
                                "digest_spec": pkg_digest.DIGEST_SPEC,
                                "at_launch": {"package_content_sha256": {"gx-bio-entity": "1" * 64}},
                                "at_finish": {"package_content_sha256": {"gx-bio-entity": "1" * 64}},
                            }
                        },
                    )
                )

                # Case 4b: Same key + same value deduplicates cleanly on BOTH entry points
                cb_same = lambda cap, exe, probe: {"package_content_sha256:gx-bio-entity": gbe_dig}
                gid_same = _graph_identity(cb_same)
                self.assertEqual(gid_same["method_dependencies"]["package_content_sha256:gx-bio-entity"], gbe_dig)
                j_same = _submit_direct(cb_same, "same")
                man_same = p0_manifest.read_manifest(conn, j_same["job_id"])
                self.assertEqual(man_same["admission"]["method_dependencies"]["package_content_sha256:gx-bio-entity"], gbe_dig)

                # Case 4c & 4d: Reserved key conflict & conflicting value rejected loudly on BOTH entry points
                for idx_bad, bad_cb in enumerate((
                    lambda cap, exe, probe: {"package_content_digest_spec": "bad/0"},
                    lambda cap, exe, probe: {"package_content_sha256:gx-bio-entity": ""},
                    lambda cap, exe, probe: {"package_content_sha256:gx-bio-entity": "f" * 64},
                    lambda cap, exe, probe: {"gx-bio-entity": "0.0.0-conflict"},
                )):
                    with self.assertRaises(SchemaInvalid):
                        _graph_identity(bad_cb)
                    with self.assertRaises(SchemaInvalid):
                        _submit_direct(bad_cb, f"bad_{idx_bad}")

    # ------------------------------------------------------------------
    # 15. Phase 5C.0a: Shipped version_routing.json single-chain format invariant & reverse counterexample
    # ------------------------------------------------------------------
    def test_15_phase5c0a_version_routing_single_chain_format_and_equivalence(self):
        from gx_core.p0 import upgrade_flags, version_routing

        raw_doc = json.loads((HARNESS_ROOT / "config/version_routing.json").read_text(encoding="utf-8"))
        families = raw_doc.get("families") or {}
        self.assertGreaterEqual(len(families), 35)

        quarantine_only = 0
        chain_count = 0
        for fam_id, entry in families.items():
            # Shipped config MUST NOT carry legacy split keys
            self.assertNotIn("verified_default_version", entry, fam_id)
            self.assertNotIn("verified_fallback_versions", entry, fam_id)
            if "verified_versions" in entry:
                chain = entry["verified_versions"]
                self.assertIsInstance(chain, list, fam_id)
                self.assertGreater(len(chain), 0, f"Empty verified_versions chain on {fam_id}")
                self.assertEqual(len(chain), len(set(chain)), f"Duplicate version in {fam_id}: {chain}")
                for item in chain:
                    self.assertIsInstance(item, str, fam_id)
                    self.assertIn("@", item, f"Unversioned item in {fam_id}: {item}")
                    self.assertEqual(item.rpartition("@")[0], fam_id, f"Cross-family ref in {fam_id}: {item}")
                chain_count += 1
            else:
                # Quarantine-only or retired/superseded family must explicitly be compatibility_confirmed=False
                self.assertIs(entry.get("compatibility_confirmed"), False, fam_id)
                self.assertTrue(entry.get("quarantined_versions") or entry.get("superseded_by"), fam_id)
                quarantine_only += 1
        self.assertGreaterEqual(chain_count, 35)
        self.assertGreaterEqual(quarantine_only, 1)

        # Reverse counterexample (Codex G-275/G-277): folding legacy_verified_version into explicit
        # verified_versions changes resolution_source from fallback_verified_binding to verified_default_route
        # and drops gap_report — proving legacy_verified_version must stay separate unless explicitly declared.
        scope_leg_only = {
            "enabled": {"sig@1", "sig@4"},
            "selectable": set(),
            "disabled": set(),
            "is_banned": lambda _c: False,
            "unavailable": set(),
            "pi_method_groups": {"*": {"sig@1", "sig@4"}},
        }
        fam_clean = {
            "sig": {
                "compatibility_confirmed": True,
                "verified_versions": ["sig@3", "sig@2"],
                "legacy_verified_version": "sig@1",
                "quarantined_versions": ["sig@4"],
                "gaps": ["historical_gap"],
            }
        }
        fam_folded = {
            "sig": {
                "compatibility_confirmed": True,
                "verified_versions": ["sig@3", "sig@2", "sig@1"],
                "legacy_verified_version": "sig@1",
                "quarantined_versions": ["sig@4"],
                "gaps": ["historical_gap"],
            }
        }
        res_clean, _, err_clean, rec_clean = version_routing.resolve_with_receipt(
            "sig", scope_leg_only, routing_overrides=fam_clean,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        res_fold, _, err_fold, rec_fold = version_routing.resolve_with_receipt(
            "sig", scope_leg_only, routing_overrides=fam_folded,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertIsNone(err_clean)
        self.assertIsNone(err_fold)
        self.assertEqual(res_clean, "sig@1")
        self.assertEqual(res_fold, "sig@1")
        self.assertEqual(rec_clean["resolution_source"], "fallback_verified_binding")
        self.assertIn("gap_report", rec_clean)
        self.assertEqual(rec_fold["resolution_source"], "verified_default_route")
        self.assertNotIn("gap_report", rec_fold)

    # ------------------------------------------------------------------
    # 16. Phase 5C.0b: Single-source gx.site_access/2, yeast @2 archival, and release catalog invariants
    # ------------------------------------------------------------------
    def test_16_phase5c0b_single_source_site_access_v2_and_release_invariants(self):
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import atomic_select, capability_views, pi_method_scope, upgrade_flags, version_routing
        from gx_core.plugins import catalog_invariants

        # 16a. Shipped release passes all catalog invariants with 0 problems
        self.assertEqual(catalog_invariants.release_catalog_problems(), [])

        # 16b. gx.site_access/2 shape lock: no legacy mirror keys, preserves original default_collections prefix order
        raw_site = json.loads((HARNESS_ROOT / "config/science_site_access.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_site.get("schema"), capability_views.SITE_ACCESS_V2_SCHEMA)
        expected_prefix = [
            "public_sources",
            "public_databases",
            "archived_structure",
            "cpu_analysis",
            "macrocycle_design",
            "enzyme_mining",
            "fold_orthogonal",
            "enzyme_stability",
            "enzyme_activity",
            "trehalase_design",
            "protein_design",
            "rna_aptamer_design",
        ]
        self.assertEqual(raw_site.get("default_collections", [])[: len(expected_prefix)], expected_prefix)
        self.assertFalse(hasattr(capability_views, "_unified_collections"))

        # Reject legacy collection-mirror keys on a gx.site_access/2 document
        with self.assertRaises(SchemaInvalid):
            capability_views.resolve_site_collections(
                site={"schema": "gx.site_access/2", "public_sources": {}},
                release_collections={"public_sources": {}},
            )

        # 16c. Omitted default_collections inherits shipped (not extra-only); explicit [] stays empty;
        #      extra_grants does NOT auto-enable unselected collections; deny applies last across release + extra_grants
        rel_sample = {
            "col_a": {"org.test.p@1.0.0": ["m-a@1", "m-b@1"]},
            "col_b": {"org.test.p@1.0.0": ["m-c@1"]},
        }
        defs_omitted, eff_omitted, _ = capability_views.resolve_site_collections(
            site={
                "schema": "gx.site_access/2",
                "extra_grants": {"col_extra": {"org.test.x@1.0.0": ["m-x@1"]}},
            },
            release_collections=rel_sample,
        )
        self.assertEqual(defs_omitted, ["col_a", "col_b"])  # extra-only collection NOT auto-enabled
        self.assertIn("col_extra", eff_omitted)

        defs_empty, _, _ = capability_views.resolve_site_collections(
            site={"schema": "gx.site_access/2", "default_collections": []},
            release_collections=rel_sample,
        )
        self.assertEqual(defs_empty, [])

        defs_denied, eff_denied, deny_map = capability_views.resolve_site_collections(
            site={
                "schema": "gx.site_access/2",
                "default_collections": ["col_a", "col_b"],
                "extra_grants": {"col_a": {"org.test.x@1.0.0": ["m-extra@1"]}},
                "deny": {"col_a": ["m-b@1", "org.test.x@1.0.0:m-extra@1"], "col_b": ["*"]},
            },
            release_collections=rel_sample,
        )
        self.assertEqual(defs_denied, ["col_a"])  # col_b denied via "*"
        self.assertEqual(eff_denied["col_a"], {"org.test.p@1.0.0": ["m-a@1"]})
        self.assertEqual(eff_denied["col_b"], {})
        self.assertIn("*", deny_map["col_b"])

        # 16d. Yeast @2 archival preserves @3 selection (0 selection_required) & bglb-retrospective@1 is in cpu_analysis
        default_cols, effective, _ = capability_views.resolve_site_collections()
        self.assertIn("cpu_analysis", default_cols)
        cpu_methods = {m for ms in effective["cpu_analysis"].values() for m in ms}
        self.assertIn("bglb-retrospective@1", cpu_methods)
        pub_db_methods = {m for ms in effective["public_databases"].values() for m in ms}
        for yeast_fam in ("yeast-enzyme-mcp", "yeast-reaction-index", "yeast-uniprot-record"):
            self.assertNotIn(f"{yeast_fam}@2", pub_db_methods)
            self.assertIn(f"{yeast_fam}@3", pub_db_methods)
            scope_new = {
                "enabled": {f"{yeast_fam}@3"},
                "selectable": set(),
                "disabled": set(),
                "is_banned": lambda _c: False,
                "unavailable": set(),
                "pi_method_groups": {"public_databases": [f"{yeast_fam}@3"], "*": [f"{yeast_fam}@3"]},
            }
            for formal_on in (False, True):
                res, choices, err, rec = version_routing.resolve_with_receipt(
                    yeast_fam, scope_new, flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: formal_on},
                )
                self.assertIsNone(err)
                self.assertEqual(choices, [])
                self.assertEqual(res, f"{yeast_fam}@3")
                self.assertEqual(rec["resolution_source"], "single_authorized_version")

        # 16e. Legacy runs with pi_method_groups=None use active default collections; {} and {"*": ...} do NOT fall back
        site_defaults = atomic_select._site_access_default_versions()
        self.assertIn("yeast-enzyme-mcp@3", site_defaults.get("yeast-enzyme-mcp", set()))
        self.assertNotIn("yeast-enzyme-mcp@2", site_defaults.get("yeast-enzyme-mcp", set()))
        for empty_groups in ({}, {"*": ["yeast-enzyme-mcp@2", "yeast-enzyme-mcp@3"]}):
            scope_no_fallback = {
                "enabled": {"yeast-enzyme-mcp@2", "yeast-enzyme-mcp@3"},
                "selectable": set(),
                "disabled": set(),
                "is_banned": lambda _c: False,
                "unavailable": set(),
                "pi_method_groups": empty_groups,
            }
            res_nf, choices_nf, err_nf, _ = version_routing.resolve_with_receipt(
                "yeast-enzyme-mcp", scope_no_fallback,
                flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: False},
            )
            self.assertIsNone(res_nf)
            self.assertEqual(err_nf, "selection_required")
            self.assertEqual(choices_nf, ["yeast-enzyme-mcp@2", "yeast-enzyme-mcp@3"])

        # 16f. Synthetic bad release template (missing collection from default_collections & deny) caught by invariant
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            cfg.mkdir()
            for fname in ("workflow_packages.json", "version_routing.json", "science_site_access.json"):
                (cfg / fname).write_text((HARNESS_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
            bad_ssa = json.loads((cfg / "science_site_access.json").read_text(encoding="utf-8"))
            bad_ssa["default_collections"] = [c for c in bad_ssa["default_collections"] if c != "rna_aptamer_design"]
            (cfg / "science_site_access.json").write_text(json.dumps(bad_ssa, indent=2), encoding="utf-8")
            probs = catalog_invariants.release_catalog_problems(config_dir=cfg)
            self.assertTrue(any("rna_aptamer_design" in p for p in probs), probs)

    # ------------------------------------------------------------------
    # 17. Phase 5C.0c: Active-snapshot cold-start package count & read-only scoped dispatch_preview
    # ------------------------------------------------------------------
    def test_17_phase5c0c_active_snapshot_cold_start_and_scoped_preview(self):
        from gx_core.p0 import catalog_index, upgrade_flags, v62_catalog, version_routing
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        # 17a. Cold-process measurement from native prewarm + ordinary catalog query:
        #      - With valid static_catalog_index.json (Step 7B): 0 plugin bootstraps for both active & retired detail.
        #      - On live fallback (index absent/bypassed, Phase 5C.0c invariant): loads ONLY active packages
        #        (0 archived) for ordinary query, and loads archived on demand for explicit retired ref.
        probe_script = (
            "import json, sys, tempfile\n"
            "from pathlib import Path\n"
            "from gx_core import config\n"
            "from gx_core.plugins import loader, static_catalog_index\n"
            "from gx_core.p0 import catalog_index, v62_catalog\n"
            "from tests.test_wave2_brain_autonomy import _open_wave25_study\n"
            "wp = json.loads((config.CONFIG_DIR / 'workflow_packages.json').read_text(encoding='utf-8'))\n"
            "active_n = len(wp['plugins'])\n"
            "total_n = active_n + len(wp.get('archived_plugins', []))\n"
            "boot_calls = []\n"
            "orig_boot = loader.bootstrap\n"
            "def _counting_boot(*a, **kw):\n"
            "    reg = orig_boot(*a, **kw)\n"
            "    boot_calls.append(len(reg.plugins))\n"
            "    return reg\n"
            "loader.bootstrap = _counting_boot\n"
            "import unittest\n"
            "tc = unittest.TestCase()\n"
            "with tempfile.TemporaryDirectory() as td:\n"
            "    study = _open_wave25_study(tc, extra_spec={'capability_collections': ['public_sources', 'macrocycle_design']})\n"
            "    try:\n"
            "        conn, rid = study.conn, study.run_id\n"
            "        catalog_index._installed.cache_clear()\n"
            "        boot_calls.clear()\n"
            "        catalog_index.prewarm_for_query(conn, rid, {'kind': 'method', 'query': 'macrocycle'})\n"
            "        brief = {'run_id': rid, 'scope': 'run', 'goal': 'macrocycle', 'materials': []}\n"
            "        q_ord = v62_catalog.query(conn, rid, brief, {'kind': 'method', 'query': 'macrocycle', 'limit': 10})\n"
            "        idx_ord_calls = list(boot_calls)\n"
            "        q_ret = v62_catalog.query(conn, rid, brief, {'kind': 'method', 'reference': 'glycosidase-activity-review@4'})\n"
            "        idx_ret_calls = list(boot_calls)\n"
            "        # Live fallback path: bypassing static index preserves active-only then archived-on-demand loading\n"
            "        orig_load = static_catalog_index.load_valid\n"
            "        try:\n"
            "            static_catalog_index.load_valid = lambda *a, **kw: None\n"
            "            catalog_index._installed.cache_clear()\n"
            "            boot_calls.clear()\n"
            "            catalog_index.prewarm_for_query(conn, rid, {'kind': 'method', 'query': 'macrocycle'})\n"
            "            q_ord_live = v62_catalog.query(conn, rid, brief, {'kind': 'method', 'query': 'macrocycle', 'limit': 10})\n"
            "            ord_calls = list(boot_calls)\n"
            "            q_ret_live = v62_catalog.query(conn, rid, brief, {'kind': 'method', 'reference': 'glycosidase-activity-review@4'})\n"
            "            ret_calls = list(boot_calls)\n"
            "        finally:\n"
            "            static_catalog_index.load_valid = orig_load\n"
            "            catalog_index._installed.cache_clear()\n"
            "        print(json.dumps({\n"
            "            'active_n': active_n, 'total_n': total_n,\n"
            "            'idx_ord_calls': idx_ord_calls, 'idx_ret_calls': idx_ret_calls,\n"
            "            'ord_calls': ord_calls, 'ret_calls': ret_calls,\n"
            "            'ord_total': q_ord['total'], 'ord_total_live': q_ord_live['total'],\n"
            "            'ret_status': q_ret['status'], 'ret_ver_status': q_ret.get('version_status'),\n"
            "            'ret_status_live': q_ret_live['status'], 'ret_ver_status_live': q_ret_live.get('version_status'),\n"
            "        }))\n"
            "    finally:\n"
            "        tc.doCleanups()\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_script],
            cwd=str(HARNESS_ROOT),
            env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": f"{HARNESS_ROOT}:{HARNESS_ROOT.parent}"},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        measured = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertGreater(measured["total_n"], measured["active_n"])
        # Valid static index: 0 plugin bootstraps on both active and explicit retired detail
        self.assertEqual(measured["idx_ord_calls"], [], measured)
        self.assertEqual(measured["idx_ret_calls"], [], measured)
        # Live fallback: ordinary prewarm + query loaded ONLY the active snapshot (exact active_n, zero archived)
        self.assertEqual(measured["ord_calls"], [measured["active_n"]], measured)
        self.assertGreater(measured["ord_total"], 0)
        self.assertEqual(measured["ord_total"], measured["ord_total_live"])
        # Live fallback: explicit retired card loaded archived on demand cleanly
        self.assertEqual(measured["ret_calls"], [measured["active_n"], measured["total_n"]], measured)
        self.assertEqual(measured["ret_status"], "catalog_only")
        self.assertEqual(measured["ret_ver_status"], "superseded")
        self.assertEqual(measured["ret_status_live"], "catalog_only")
        self.assertEqual(measured["ret_ver_status_live"], "superseded")

        # 17b. Scoped read-only dispatch_preview on detail card: distinguishes catalog recommendation vs
        #      actual caller-scope bare-name resolution (formal OFF vs ON), writes 0 routing receipts,
        #      and honors Module explicit_method_choices.
        study = _open_wave25_study(self, extra_spec={"capability_collections": ["public_sources", "macrocycle_design"]})
        conn, rid = study.conn, study.run_id
        brief = {"run_id": rid, "scope": "run", "goal": "macrocycle", "materials": []}
        # Read detail for an active governed method
        detail = v62_catalog.query(conn, rid, brief, {"kind": "method", "reference": "macrocycle-stage1-filter@9"})
        preview = detail.get("dispatch_preview")
        self.assertIsInstance(preview, dict)
        self.assertTrue(preview["advisory_only"])
        self.assertEqual(preview["scope"], "run")
        self.assertEqual(preview["bare_name"], "macrocycle-stage1-filter")
        self.assertEqual(preview["explicit_pin"], "macrocycle-stage1-filter@9")
        self.assertEqual(preview["explicit_resolved_capability"], "macrocycle-stage1-filter@9")
        self.assertIsNone(preview["explicit_refusal_reason"])
        # Strictly read-only: zero rows written to p0_node_routing_receipts
        rc_cnt = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='p0_node_routing_receipts'"
        ).fetchone()[0]
        if rc_cnt:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM p0_node_routing_receipts").fetchone()[0], 0)

        # Neutral divergence counterexample (Codex G-274/G-277): catalog recommends @2, named group has only @1.
        # Formal OFF -> bare resolves @1 (differs_from_catalog_default=True), explicit resolves @2.
        # Formal ON  -> bare resolves @2 (differs_from_catalog_default=False).
        fake_scope = {
            "enabled": set(),
            "selectable": {"sig@1", "sig@2"},
            "disabled": set(),
            "is_banned": lambda _c: False,
            "unavailable": set(),
            "pi_method_groups": {"grp": ["sig@1"], "*": ["sig@1", "sig@2"]},
        }
        fake_routing = {
            "sig": {
                "compatibility_confirmed": True,
                "verified_versions": ["sig@2", "sig@1"],
                "default_when_flag_off": False,
            }
        }
        orig_resolve = version_routing.resolve_with_receipt
        orig_fam = version_routing.family_declaration
        with mock.patch("gx_core.p0.atomic_select.authorized_scope", return_value=fake_scope), \
             mock.patch.object(version_routing, "family_declaration", side_effect=lambda f, **kw: orig_fam(f, **{**kw, "routing_overrides": fake_routing})):
            for formal_on, exp_bare, exp_diff in ((False, "sig@1", True), (True, "sig@2", False)):
                with mock.patch.object(
                    version_routing, "resolve_with_receipt",
                    side_effect=lambda cap, sc, conn=None, run_id=None, _on=formal_on: orig_resolve(
                        cap, sc, conn=conn, run_id=run_id,
                        routing_overrides=fake_routing,
                        flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: _on},
                    ),
                ):
                    prev = catalog_index._detail_dispatch_preview(
                        conn, rid, "run",
                        {"kind": "method", "reference": "sig@2"},
                        {"version_status": "verified_default"},
                    )
                    self.assertEqual(prev["bare_resolved_capability"], exp_bare)
                    self.assertEqual(prev["explicit_resolved_capability"], "sig@2")
                    self.assertEqual(prev["differs_from_catalog_default"], exp_diff)
                    self.assertTrue(prev["advisory_only"])

        # Module explicit_method_choices=True: preview must NOT claim unselected options are selectable
        fake_mod = {
            "module_instance_id": "mod_explicit_1",
            "grant_json": json.dumps({
                "tools": ["gx_query_catalog", "gx_select_capability"],
                "capabilities": [],
                "explicit_method_choices": True,
                "local_binding_revision": 0,
            }),
        }
        with mock.patch("gx_core.p0.v62_modules.require_active", return_value=fake_mod), \
             mock.patch("gx_core.p0.module_methods.options", return_value={"macrocycle-stage1-filter@9": {"method": "macrocycle-stage1-filter@9", "digest": "a" * 64}}), \
             mock.patch("gx_core.p0.module_methods.catalog", return_value=[]):
            mod_prev = catalog_index._detail_dispatch_preview(
                conn, rid, "module:mod_explicit_1",
                {"kind": "method", "reference": "macrocycle-stage1-filter@9"},
                {"version_status": "verified_default"},
            )
            self.assertEqual(mod_prev["scope"], "module:mod_explicit_1")
            self.assertIsNone(mod_prev["explicit_resolved_capability"])
            self.assertEqual(mod_prev["explicit_refusal_reason"], "outside_scope")

    # ------------------------------------------------------------------
    # 18. Phase 5C.1: Pure gx_bio_entity parts, sanctioned sibling_job_output, & host disable_cross_node_reuse
    # ------------------------------------------------------------------
    def test_18_phase5c1_pure_parts_sibling_output_and_reuse_isolation(self):
        from types import SimpleNamespace
        import gx_bio_entity as gbe
        from gx_core.artifacts import ArtifactService
        from gx_core.capabilities import contract as capability_contract
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import v6_jobs, v6_method_context
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        # 18a. Pure stateless prepare_design_target: preserves insertion code, detects CA-CA > 4.5 A break,
        #      builds bidirectional residue & hotspot crosswalk with zero disk I/O.
        pdb_with_icode_and_break = (
            "ATOM      1  N   ALA A  45       0.000   0.000   0.000  1.00 20.00           N\n"
            "ATOM      2  CA  ALA A  45       1.458   0.000   0.000  1.00 20.00           C\n"
            "ATOM      3  C   ALA A  45       2.009   1.420   0.000  1.00 20.00           C\n"
            "ATOM      4  O   ALA A  45       1.251   2.390   0.000  1.00 20.00           O\n"
            "ATOM      5  N   GLY A  45A      3.330   1.520   0.000  1.00 20.00           N\n"
            "ATOM      6  CA  GLY A  45A      4.000   2.800   0.000  1.00 20.00           C\n"
            "ATOM      7  C   GLY A  45A      5.500   2.700   0.000  1.00 20.00           C\n"
            "ATOM      8  O   GLY A  45A      6.100   1.650   0.000  1.00 20.00           O\n"
            "ATOM      9  N   VAL A  60      15.000   0.000   0.000  1.00 20.00           N\n"
            "ATOM     10  CA  VAL A  60      16.450   0.000   0.000  1.00 20.00           C\n"
            "ATOM     11  C   VAL A  60      17.000   1.420   0.000  1.00 20.00           C\n"
            "ATOM     12  O   VAL A  60      16.250   2.390   0.000  1.00 20.00           O\n"
            "HETATM   13  O   HOH A 201      25.000  25.000  25.000  1.00 30.00           O\n"
            "END\n"
        ).encode("utf-8")
        prep = gbe.prepare_design_target(
            pdb_with_icode_and_break, "pdb",
            target_chains=["A"],
            hotspots=["A45", "A45A", "A999"],
        )
        self.assertEqual(prep["target_chains"], ["A"])
        self.assertEqual(prep["sequences"], {"A": "AGV"})
        self.assertEqual(prep["remapped_hotspots"], ["A1", "A2"])
        self.assertEqual(prep["unresolved_hotspots"], ["A999"])
        self.assertEqual(len(prep["chain_breaks"]), 1)
        self.assertGreater(prep["chain_breaks"][0]["ca_distance_angstrom"], 4.5)
        self.assertEqual(prep["chain_breaks"][0]["after_orig_icode"], "A")
        self.assertEqual(prep["chain_breaks"][0]["before_orig_resseq"], 60)
        self.assertEqual(len(prep["residue_crosswalk"]), 3)
        self.assertEqual(prep["residue_crosswalk"][1]["orig_icode"], "A")
        self.assertEqual(prep["residue_crosswalk"][1]["new_resseq"], 2)

        # 18b. Pure 3-stage assessment building blocks + format-copy raw_measurements hygiene
        resolved_in = gbe.resolve_assessment_inputs(
            {
                "target_id": "T_SYN",
                "candidates": [{"candidate_id": "c1", "sequence": "AGV", "binder_chain": "B"}],
            },
            {"target_id": "T_SYN", "target_chains": ["A"]},
        )
        self.assertEqual(resolved_in["target_id"], "T_SYN")
        self.assertEqual(resolved_in["candidates"][0]["binder_chain"], "B")
        norm = gbe.normalize_cohort_candidates(
            [
                {"candidate_id": "c1", "member_id": "c1_cif", "evaluation_id": "eval_1", "sequence": "ACDEF",
                 "raw_measurements": {"score": 0.9}, "verdict": "PASS"},
                {"candidate_id": "c1", "member_id": "c1_pdb", "evaluation_id": "eval_1", "sequence": "ACDEF",
                 "raw_measurements": {"score": 0.9}, "verdict": "PASS"},
            ],
            capability="test-eval@1",
            chemistry="head_to_tail_amide",
        )
        self.assertIn("raw_measurements", norm[0])
        self.assertNotIn("raw_measurements", norm[1])  # format copy MUST omit raw_measurements completely

        # 18c. Sanctioned MethodContext.sibling_job_output:
        #      (i) positive parity + real sibling_job_output edge provenance (not direct_artifact_ref)
        #      (ii) negative counterexample #1: visible anchor + invisible target -> SchemaInvalid without leaking names
        #      (iii) negative counterexample #2: visible target with malformed non-JSON bytes on JSON port -> input_contract_mismatch
        study = _open_wave25_study(self, extra_spec={"capability_collections": ["public_sources"]})
        conn, rid = study.conn, study.run_id
        arts = ArtifactService(conn)
        in_man = arts.make_input_manifest(namespace=f"{rid}/sib_in", run_id=rid, entries=[])
        anchor_art = arts.publish_bytes(
            namespace=f"{rid}/sib_out", rel_path="cohort.json", run_id=rid,
            kind="candidate_cohort", media_type="application/json", data=b'{"schema":"gx.candidate_cohort/4"}',
            origin="JOB_OUTPUT", job_id="gxj_sib_src",
        )
        good_sib = arts.publish_bytes(
            namespace=f"{rid}/sib_out", rel_path="metrics.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"ok":true}',
            origin="JOB_OUTPUT", job_id="gxj_sib_src",
        )
        bad_json_sib = arts.publish_bytes(
            namespace=f"{rid}/sib_out", rel_path="corrupt.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b"<<<NOT VALID JSON>>>",
            origin="JOB_OUTPUT", job_id="gxj_sib_src",
        )
        secret_sib = arts.publish_bytes(
            namespace=f"{rid}/sib_out", rel_path="secret.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"secret":1}',
            origin="JOB_OUTPUT", job_id="gxj_sib_src",
        )
        from gx_core.p0 import manifest as p0_manifest
        adm_doc = {
            "schema": "gx.execution-manifest.admission/1",
            "job_id": "gxj_sib_src", "run_id": rid,
            "capability": {"id": "src-cap", "version": "1", "sha256": "0" * 64},
            "inputs": [], "input_manifest": {"artifact_ref": in_man.artifact_ref, "sha256": in_man.sha256},
            "parameters": {},
            "output_declarations": [
                {"name": "cohort.json", "kind": "candidate_cohort", "nature": "model_prediction"},
                {"name": "metrics.json", "kind": "json_artifact", "nature": "model_prediction"},
                {"name": "corrupt.json", "kind": "json_artifact", "nature": "model_prediction"},
                {"name": "secret.json", "kind": "json_artifact", "nature": "model_prediction"},
            ],
        }
        adm_sha = ids.sha256_of_obj(adm_doc)
        comp_doc = {
            "schema": "gx.execution-manifest.completion/1",
            "job_id": "gxj_sib_src", "run_id": rid, "status": "SUCCEEDED",
            "admission_sha256": adm_sha, "logs": [],
            "outputs": [
                {"output_name": "cohort.json", "declaration_name": "cohort.json", "nature": "model_prediction", "source_inputs": [],
                 "artifact_ref": anchor_art.artifact_ref, "kind": "candidate_cohort",
                 "sha256": anchor_art.sha256, "runner_sha256": anchor_art.sha256, "bytes": anchor_art.bytes},
                {"output_name": "metrics.json", "declaration_name": "metrics.json", "nature": "model_prediction", "source_inputs": [],
                 "artifact_ref": good_sib.artifact_ref, "kind": "json_artifact",
                 "sha256": good_sib.sha256, "runner_sha256": good_sib.sha256, "bytes": good_sib.bytes},
                {"output_name": "corrupt.json", "declaration_name": "corrupt.json", "nature": "model_prediction", "source_inputs": [],
                 "artifact_ref": bad_json_sib.artifact_ref, "kind": "json_artifact",
                 "sha256": bad_json_sib.sha256, "runner_sha256": bad_json_sib.sha256, "bytes": bad_json_sib.bytes},
                {"output_name": "secret.json", "declaration_name": "secret.json", "nature": "model_prediction", "source_inputs": [],
                 "artifact_ref": secret_sib.artifact_ref, "kind": "json_artifact",
                 "sha256": secret_sib.sha256, "runner_sha256": secret_sib.sha256, "bytes": secret_sib.bytes},
            ],
        }
        adm_json = ids.canonical_json(adm_doc)
        comp_json = ids.canonical_json(comp_doc)
        conn.execute(
            "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
            "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
            "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at,finished_at,outcome_json) "
            "VALUES('gxj_sib_src',?,'src-cap','1','env','SUCCEEDED','idem_sib','{}','LOCAL',?,'{}','{}','APPLIED',30,'st','res','2026-12-14T00:00:00Z','2026-12-14T00:00:01Z',?)",
            (rid, in_man.artifact_ref, ids.canonical_json({"outputs": comp_doc["outputs"]})),
        )
        conn.execute(
            "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
            ("gxj_sib_src", adm_json, adm_sha, comp_json, ids.sha256_of_obj(comp_doc)),
        )
        conn.commit()

        # Negative #1: visible anchor, invisible secret target -> blocked & zero sibling leakage
        ctx_invis = v6_method_context.MethodContext(
            conn, rid, [anchor_art.artifact_ref],
            visible_refs={anchor_art.artifact_ref, good_sib.artifact_ref},
        )
        with self.assertRaises(SchemaInvalid) as err_invis:
            ctx_invis.sibling_job_output(anchor_art.artifact_ref, "secret.json", role="metrics")
        self.assertEqual(err_invis.exception.details["reason"], "sibling_output_not_visible")
        self.assertEqual(err_invis.exception.details["missing_role"], "metrics")
        self.assertNotIn(secret_sib.artifact_ref, str(err_invis.exception))
        self.assertNotIn("metrics.json", str(err_invis.exception))

        # Bind through real v6_jobs.bind_inputs with a synthetic method declaring authorized_lookup on metrics
        syn_manifest = {
            "capability_id": "syn-sib-consumer",
            "version": "1",
            "entry": {"argv_template": ["{env.python}", "run.py", "--anchor", "{in.anchor}", "--metrics", "{in.metrics}"]},
            "input_roles": {
                "anchor": {"media_type": "application/json", "accepts": "JSON cohort"},
                "metrics": {"media_type": "application/json", "accepts": "JSON metrics report"},
            },
            "outputs": [{"name": "out.json", "kind": "json_artifact"}],
            "method_card": {"method": {"summary": "syn"}, "limitations": []},
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {"metrics": {"authorized_lookup": True}},
                }
            },
        }
        syn_method = {"manifest": syn_manifest, "bundle": {"manifest": syn_manifest}}
        def _bind_good(c, cap, refs, params):
            m_ref = c.sibling_job_output(refs[0], "metrics.json", role="metrics")
            return {"anchor": refs[0], "metrics": m_ref}, params
        def _bind_corrupt(c, cap, refs, params):
            m_ref = c.sibling_job_output(refs[0], "corrupt.json", role="metrics")
            return {"anchor": refs[0], "metrics": m_ref}, params

        g_in = [{"input_index": 0, "source_artifact_ref": anchor_art.artifact_ref,
                 "upstream_node_id": "node_src", "consumption_path": "named_port", "upstream_output_name": "cohort.json"}]
        bound_edges: dict = {}
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_good, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            bound_map, _ = v6_jobs.bind_inputs(
                conn, rid, "syn-sib-consumer@1", syn_method,
                [anchor_art.artifact_ref], {}, writable=False,
                visible_refs={anchor_art.artifact_ref, good_sib.artifact_ref, bad_json_sib.artifact_ref},
                graph_inputs=g_in, bound_edges=bound_edges,
                input_edges=[{"role": "anchor", "ref": anchor_art.artifact_ref, "seq": 0, "origin": "explicit"}],
            )
        self.assertEqual(bound_map["metrics"], good_sib.artifact_ref)
        self.assertEqual(bound_edges["metrics"].origin, "sibling_job_output")
        self.assertEqual(bound_edges["metrics"].consumption_path, "sibling_job_output")
        self.assertEqual(bound_edges["metrics"].upstream_output_name, "metrics.json")
        self.assertEqual(bound_edges["metrics"].upstream_node_id, "node_src")

        # Negative #2: visible target with malformed non-JSON bytes on JSON port -> input_contract_mismatch!
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_corrupt, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            with self.assertRaises(SchemaInvalid) as err_corrupt:
                v6_jobs.bind_inputs(
                    conn, rid, "syn-sib-consumer@1", syn_method,
                    [anchor_art.artifact_ref], {}, writable=False,
                    visible_refs={anchor_art.artifact_ref, good_sib.artifact_ref, bad_json_sib.artifact_ref},
                    graph_inputs=g_in,
                    input_edges=[{"role": "anchor", "ref": anchor_art.artifact_ref, "seq": 0, "origin": "explicit"}],
                )
        self.assertEqual(err_corrupt.exception.details.get("reason"), "input_contract_mismatch")

        # 18d. Host-enforced disable_cross_node_reuse: validates bool in schema & isolates distinct graph nodes
        #      even when caller omits independent_repeat OR explicitly passes independent_repeat=False.
        no_reuse_manifest = {
            **syn_manifest,
            "applicable_domain": {"gx.method_contract/1": {"disable_cross_node_reuse": True}},
        }
        self.assertEqual(capability_contract.method_contract_problems(no_reuse_manifest), [])
        bad_reuse_manifest = {
            **syn_manifest,
            "applicable_domain": {"gx.method_contract/1": {"disable_cross_node_reuse": "yes"}},
        }
        self.assertTrue(capability_contract.method_contract_problems(bad_reuse_manifest))

        base_id = {"version": 2, "randomness": [{"mode": "deterministic"}], "program_sha256": "a" * 64}
        node_a_omit = {"node_id": "node_a", "run_id": rid, "branch_id": "br_1", "spec_json": json.dumps({})}
        node_b_omit = {"node_id": "node_b", "run_id": rid, "branch_id": "br_1", "spec_json": json.dumps({})}
        node_a_false = {"node_id": "node_a", "run_id": rid, "branch_id": "br_1", "spec_json": json.dumps({"independent_repeat": False})}
        node_b_false = {"node_id": "node_b", "run_id": rid, "branch_id": "br_1", "spec_json": json.dumps({"independent_repeat": False})}

        # Without disable_cross_node_reuse -> identical scope across nodes (allows reuse)
        self.assertEqual(
            v6_jobs._reuse_scope(conn, node_a_omit, [], base_id, method_manifest=syn_manifest),
            v6_jobs._reuse_scope(conn, node_b_omit, [], base_id, method_manifest=syn_manifest),
        )
        # With disable_cross_node_reuse=True -> distinct independent_node even when independent_repeat omitted or False!
        sc_a1 = v6_jobs._reuse_scope(conn, node_a_omit, [], base_id, method_manifest=no_reuse_manifest)
        sc_b1 = v6_jobs._reuse_scope(conn, node_b_omit, [], base_id, method_manifest=no_reuse_manifest)
        self.assertEqual(sc_a1, {"independent_node": "node_a"})
        self.assertEqual(sc_b1, {"independent_node": "node_b"})
        self.assertNotEqual(sc_a1, sc_b1)
        sc_a2 = v6_jobs._reuse_scope(conn, node_a_false, [], base_id, method_manifest=no_reuse_manifest)
        sc_b2 = v6_jobs._reuse_scope(conn, node_b_false, [], base_id, method_manifest=no_reuse_manifest)
        self.assertEqual(sc_a2, {"independent_node": "node_a"})
        self.assertEqual(sc_b2, {"independent_node": "node_b"})

    # ------------------------------------------------------------------
    # 19. Phase 5C.2: Unified Macrocycle Fleet, Co-Loading, Neutral 3-Way Cap/Budget, & Real CPU Smoke
    # ------------------------------------------------------------------
    def test_19_phase5c2_unified_macrocycle_fleet_coload_and_neutral_budget(self):
        import ast
        import re
        from gx_core import budgets as gx_budgets
        from gx_core.artifacts import ArtifactService
        from gx_core.capabilities import contract as capability_contract, shipped
        from gx_core.errors import BudgetExceeded, SchemaInvalid
        from gx_core.p0 import v6_jobs
        from gx_core.plugins import catalog, catalog_invariants, loader
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        install_root = config.HARNESS_ROOT / "plugins" / "installed"
        wp_path = config.CONFIG_DIR / "workflow_packages.json"
        vr_path = config.CONFIG_DIR / "version_routing.json"
        mct_path = config.CONFIG_DIR / "method_card_taxonomy.json"
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        vr = json.loads(vr_path.read_text(encoding="utf-8"))
        mct = json.loads(mct_path.read_text(encoding="utf-8"))

        new_12 = [
            "org.gx.macrocycle-target-prep/1.3.0",
            "org.gx.seq-mpnn/1.3.0",
            "org.gx.macrocycle-rosetta-bridge/1.1.0",
            "org.gx.biophys-filter/1.4.0",
            "org.gx.model-rfd4/1.4.0",
            "org.gx.macrocycle-boltzgen/1.3.0",
            "org.gx.model-colabdesign/2.1.0",
            "org.gx.macrocycle-cofold-eval/1.4.0",
            "org.gx.model-af2-macrocycle/1.1.0",
            "org.gx.eval-cards.macrocycle/1.7.0",
            "org.gx.eval-cards.macrocycle-rosetta/1.0.0",
            "org.gx.knowledge.macrocycle-design-playbook/2.3.0",
        ]
        retired_40 = [
            "org.gx.macrocycle-closure/1.0.0", "org.gx.macrocycle-closure/1.0.1",
            "org.gx.macrocycle-closure/1.0.2", "org.gx.macrocycle-closure/1.0.3",
            "org.gx.macrocycle-target-prep/1.0.0", "org.gx.macrocycle-target-prep/1.1.0",
            "org.gx.macrocycle-target-prep/1.2.0", "org.gx.macrocycle-target-prep/1.2.1",
            "org.gx.macrocycle-target-prep/1.2.2",
            "org.gx.model-rfd4/1.2.0",
            "org.gx.macrocycle-boltzgen/1.0.0", "org.gx.macrocycle-boltzgen/1.1.0",
            "org.gx.macrocycle-boltzgen/1.2.0", "org.gx.macrocycle-boltzgen/1.2.1",
            "org.gx.seq-mpnn/1.1.0", "org.gx.seq-mpnn/1.2.0",
            "org.gx.macrocycle-rosetta-bridge/1.0.0",
            "org.gx.biophys-filter/1.2.0", "org.gx.biophys-filter/1.3.0", "org.gx.biophys-filter/1.3.1",
            "org.gx.macrocycle-cofold-eval/1.0.0", "org.gx.macrocycle-cofold-eval/1.1.0",
            "org.gx.macrocycle-cofold-eval/1.3.1", "org.gx.macrocycle-cofold-eval/1.3.2",
            "org.gx.model-af2-macrocycle/1.0.0", "org.gx.model-af2-macrocycle/1.0.1",
            "org.gx.model-af2-macrocycle/1.0.2", "org.gx.model-af2-macrocycle/1.0.3",
            "org.gx.eval-cards.macrocycle/1.0.0", "org.gx.eval-cards.macrocycle/1.1.0",
            "org.gx.eval-cards.macrocycle/1.4.0", "org.gx.eval-cards.macrocycle/1.5.1",
            "org.gx.eval-cards.macrocycle/1.6.1",
            "org.gx.knowledge.macrocycle-design-playbook/1.0.0",
            "org.gx.knowledge.macrocycle-design-playbook/1.1.0",
            "org.gx.knowledge.macrocycle-design-playbook/1.2.0",
            "org.gx.knowledge.macrocycle-design-playbook/1.2.1",
            "org.gx.knowledge.macrocycle-design-playbook/2.0.0",
            "org.gx.knowledge.macrocycle-design-playbook/2.1.0",
            "org.gx.knowledge.macrocycle-design-playbook/2.2.0",
        ]
        self.assertEqual(len(retired_40), 40)

        # 19a. Release catalog invariants, AST purity (0 gx_struct_math, 0 ._conn), 0 .pyc, co-loading & retirement
        probs = catalog_invariants.release_catalog_problems(
            check_new_knowledge_pins=("macrocycle-design-playbook@2.3.0",),
            strict_taxonomy_packages=new_12,
        )
        self.assertEqual(probs, [], f"Catalog invariant problems: {probs}")

        active_paths = {r["path"] for r in wp["plugins"]}
        archived_paths = {r["path"] for r in wp["archived_plugins"]}
        for rel in new_12:
            self.assertIn(rel, active_paths)
        for rel in retired_40:
            self.assertNotIn(rel, active_paths)
            self.assertIn(rel, archived_paths)

        # Co-loading: colabdesign 2.0.0 (protein) + 2.1.0 (macrocycle) + eval-cards 1.3.1 (protein) + 1.7.0 (CPU) + rosetta 1.0.0
        self.assertIn("org.gx.model-colabdesign/2.0.0", active_paths)
        self.assertIn("org.gx.model-colabdesign/2.1.0", active_paths)
        self.assertIn("colabdesign-macrocycle-design@1", wp["archived_methods"].get("org.gx.model-colabdesign/2.0.0", []))
        self.assertIn("org.gx.eval-cards.macrocycle/1.3.1", active_paths)
        self.assertIn("org.gx.model-rfd4/1.3.0", active_paths)
        self.assertIn("org.gx.biophys-filter/1.0.0", active_paths)

        # Zero .pyc anywhere inside installed plugins
        pyc_files = list(install_root.rglob("*.pyc"))
        self.assertEqual(pyc_files, [], f"Found stray .pyc inside installed plugins: {pyc_files[:5]}")

        # AST audit: 0 gx_struct_math imports, 0 ._conn attribute accesses across all 12 new packages
        for rel in new_12:
            pkg_dir = install_root / rel
            for py_file in pkg_dir.rglob("*.py"):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertFalse(alias.name.startswith("gx_struct_math"), f"{py_file}: imports {alias.name}")
                    elif isinstance(node, ast.ImportFrom):
                        self.assertFalse((node.module or "").startswith("gx_struct_math"), f"{py_file}: from {node.module}")
                    elif isinstance(node, ast.Attribute):
                        self.assertNotEqual(node.attr, "_conn", f"{py_file}: accesses ._conn")

        # Playbook @2.3.0 companion taxonomy ALSO contains zero governed @<digits> execution pins
        pb_entry = next(e for e in mct["entries"] if e.get("capability_version") == "macrocycle-design-playbook@2.3.0")
        pb_wc_text = json.dumps(pb_entry.get("workflow_card", {}), ensure_ascii=False)
        governed_fams = sorted(
            fam for fam, spec in vr["families"].items()
            if isinstance(spec, dict) and spec.get("verified_versions") and not fam.endswith("-playbook")
        )
        pin_re = re.compile(r"(?<![A-Za-z0-9_.-])(" + "|".join(re.escape(f) for f in governed_fams) + r")@[0-9]+(?![A-Za-z0-9_.-])")
        self.assertEqual(pin_re.findall(pb_wc_text), [], f"Playbook workflow_card must use bare names: {pb_wc_text}")

        # Load all active packages via loader.bootstrap (verifying co-loading & env split)
        pins = [catalog.Pin(*r["path"].split("/", 1), r["sha256"]) for r in wp["plugins"]]
        reg = loader.bootstrap(install_root=install_root, catalog_path=wp_path, selected=pins)
        self.assertEqual(reg.failures, {})

        # Verify pure-CPU vs PyRosetta eval card split & mpnn disable_cross_node_reuse
        def _load_cap(rel_pkg: str, cap_id: str):
            pid, pver = rel_pkg.split("/", 1)
            pkg = reg.get(pid, pver)
            for ref in pkg.contributions.capabilities:
                b = shipped._package_bundle(pkg, ref)
                m = b["manifest"]
                if f"{m['capability_id']}@{m['version']}" == cap_id:
                    return pkg, m, pkg.contributions.goal_methods[cap_id]
            raise AssertionError(f"{cap_id} not found in {rel_pkg}")

        _, m_freeze, _ = _load_cap("org.gx.eval-cards.macrocycle/1.7.0", "eval-macrocycle-profile-freeze@3")
        _, m_cons, _ = _load_cap("org.gx.eval-cards.macrocycle/1.7.0", "eval-macrocycle-orthogonal-consensus@6")
        _, m_dev, _ = _load_cap("org.gx.eval-cards.macrocycle-rosetta/1.0.0", "eval-macrocycle-interface-developability@7")
        _, m_mpnn, gm_mpnn = _load_cap("org.gx.seq-mpnn/1.3.0", "mpnn-sequence-design@4")
        self.assertEqual(m_freeze["env_id"], "control-plane-python")
        self.assertEqual(m_cons["env_id"], "control-plane-python")
        self.assertEqual(m_dev["env_id"], "gx-rosetta-mcp")
        self.assertTrue((m_mpnn["applicable_domain"]["gx.method_contract/1"]).get("disable_cross_node_reuse"))

        # 19b. Neutral 3-way cap/budget contract:
        #   (i) above-old-cap valid parameters accepted cleanly
        #   (ii) genuine invalid / impossible parameters rejected
        #   (iii) over-budget request caught by GX BudgetService.reserve -> BudgetExceeded
        _, m_rfd4, gm_rfd4 = _load_cap("org.gx.model-rfd4/1.4.0", "rfd4-macrocycle-design@2")
        _, m_bg, gm_bg = _load_cap("org.gx.macrocycle-boltzgen/1.3.0", "macrocycle-boltzgen-generate@5")
        _, m_cd, gm_cd = _load_cap("org.gx.model-colabdesign/2.1.0", "colabdesign-macrocycle-design@2")
        _, m_b2, gm_b2 = _load_cap("org.gx.macrocycle-cofold-eval/1.4.0", "macrocycle-boltz2-cofold-eval@8")
        _, m_af2, gm_af2 = _load_cap("org.gx.model-af2-macrocycle/1.1.0", "af2-macrocycle-cofold-eval@5")

        # (i) Above-old-cap valid params accepted (Red Line #2: zero artificial upper caps)
        gm_rfd4.validate(None, "rfd4-macrocycle-design@2", ["s", "t"], {**m_rfd4["parameter_defaults"], "num_designs": 100, "nsteps": 200, "length_max": 40}, producers=[])
        gm_mpnn.validate(None, "mpnn-sequence-design@4", ["s", "t"], {**m_mpnn["parameter_defaults"], "num_sequences": 128}, producers=[])
        gm_bg.validate(None, "macrocycle-boltzgen-generate@5", ["s", "t"], {**m_bg["parameter_defaults"], "num_designs": 100, "length_max": 40}, producers=[])
        gm_cd.validate(None, "colabdesign-macrocycle-design@2", ["s", "t"], {**m_cd["parameter_defaults"], "ring_length": 32, "soft_iters": 300, "num_recycles": 12}, producers=[])
        gm_b2.validate(None, "macrocycle-boltz2-cofold-eval@8", ["s", "t"], {**m_b2["parameter_defaults"], "diffusion_samples": 20, "recycling_steps": 12, "sampling_steps": 200}, producers=[])
        gm_af2.validate(None, "af2-macrocycle-cofold-eval@5", ["s", "t"], {**m_af2["parameter_defaults"], "num_recycles": 12, "num_models": 5}, producers=[])

        # (ii) Genuine invalid / impossible params rejected
        with self.assertRaises((ValueError, SchemaInvalid)):
            gm_rfd4.validate(None, "rfd4-macrocycle-design@2", ["s", "t"], {**m_rfd4["parameter_defaults"], "num_designs": 0}, producers=[])
        with self.assertRaises((ValueError, SchemaInvalid)):
            gm_mpnn.validate(None, "mpnn-sequence-design@4", ["s", "t"], {**m_mpnn["parameter_defaults"], "num_sequences": 0}, producers=[])
        with self.assertRaises((ValueError, SchemaInvalid)):
            gm_af2.validate(None, "af2-macrocycle-cofold-eval@5", ["s", "t"], {**m_af2["parameter_defaults"], "num_models": 99}, producers=[])
        with self.assertRaises((ValueError, SchemaInvalid)):
            gm_cd.validate(None, "colabdesign-macrocycle-design@2", ["s", "t"], {**m_cd["parameter_defaults"], "ring_length": 2}, producers=[])

        # (iii) Over-budget request rejected by GX's existing gx_budgets.reserve (not by a plugin cap!)
        study = _open_wave25_study(self, extra_spec={"capability_collections": ["macrocycle_design", "fold_orthogonal"]})
        conn, rid = study.conn, study.run_id
        b_row = conn.execute("SELECT budget_ref FROM budgets WHERE run_id=? LIMIT 1", (rid,)).fetchone()
        self.assertIsNotNone(b_row)
        with self.assertRaises(BudgetExceeded):
            gx_budgets.reserve(
                conn,
                budget_ref=b_row["budget_ref"],
                subject_kind="job",
                subject_id="gxj_neutral_overbudget_test",
                amounts={"gpu_seconds": 10**9},
                actor="test_19",
            )

        # 19c. Real CPU worker smoke: target-prep@6 -> profile-freeze@3 -> orthogonal-consensus@6 + sanctioned sibling_job_output bind
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pdb_path = td_path / "rec.pdb"
            pdb_path.write_text(
                "ATOM      1  N   ALA A  45       0.000   0.000   0.000  1.00 20.00           N\n"
                "ATOM      2  CA  ALA A  45       1.458   0.000   0.000  1.00 20.00           C\n"
                "ATOM      3  C   ALA A  45       2.009   1.420   0.000  1.00 20.00           C\n"
                "ATOM      4  O   ALA A  45       1.251   2.390   0.000  1.00 20.00           O\n"
                "ATOM      5  N   GLY A  45A      3.330   1.520   0.000  1.00 20.00           N\n"
                "ATOM      6  CA  GLY A  45A      4.000   2.800   0.000  1.00 20.00           C\n"
                "ATOM      7  C   GLY A  45A      5.500   2.700   0.000  1.00 20.00           C\n"
                "ATOM      8  O   GLY A  45A      6.100   1.650   0.000  1.00 20.00           O\n"
                "ATOM      9  N   VAL A  60      15.000   0.000   0.000  1.00 20.00           N\n"
                "ATOM     10  CA  VAL A  60      16.450   0.000   0.000  1.00 20.00           C\n"
                "ATOM     11  C   VAL A  60      17.000   1.420   0.000  1.00 20.00           C\n"
                "ATOM     12  O   VAL A  60      16.250   2.390   0.000  1.00 20.00           O\n"
                "END\n",
                encoding="utf-8",
            )
            tp_out = td_path / "tp_out"
            tp_script = install_root / "org.gx.macrocycle-target-prep/1.3.0/job-scripts/target_prep_v6.py"
            res_tp = subprocess.run(
                [sys.executable, "-I", "-B", str(tp_script),
                 "--structure", str(pdb_path), "--target-id", "SYN_REC", "--target-chains", "A",
                 "--hotspots", "A45,A45A", "--chemistry", "head_to_tail_amide",
                 "--length-min", "8", "--length-max", "12", "--out", str(tp_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_tp.returncode, 0, f"target-prep@6 failed: {res_tp.stderr}\n{res_tp.stdout}")
            ts_doc = json.loads((tp_out / "target-spec.json").read_text(encoding="utf-8"))
            self.assertEqual(ts_doc["target_id"], "SYN_REC")
            self.assertEqual([e["chain"] for e in ts_doc["entities"]], ["A"])
            self.assertTrue((tp_out / "prepared-target.cif").is_file())
            self.assertTrue((tp_out / "evaluation-criteria.json").is_file())
            import jsonschema as _js
            _sci_validator = _js.Draft202012Validator(json.loads(SCI_SCHEMA_PATH.read_text(encoding="utf-8")))
            self.assertEqual(list(_sci_validator.iter_errors(ts_doc)), [])
            self.assertEqual(list(_sci_validator.iter_errors(json.loads((tp_out / "evaluation-criteria.json").read_text(encoding="utf-8")))), [])

            # Run eval-macrocycle-profile-freeze@3 on target-spec.json -> verify bare names only!
            pf_out = td_path / "pf_out"
            pf_script = install_root / "org.gx.eval-cards.macrocycle/1.7.0/job-scripts/eval_macrocycle_profile_freeze_v3.py"
            res_pf = subprocess.run(
                [sys.executable, "-I", "-B", str(pf_script),
                 "--target-spec", str(tp_out / "target-spec.json"),
                 "--profile", "macrocycle_strict_rfpeptides",
                 "--goal-version", "1", "--branch-revision", "r0", "--divergence-policy", "inherit",
                 "--out", str(pf_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_pf.returncode, 0, f"profile-freeze@3 failed: {res_pf.stderr}\n{res_pf.stdout}")
            ec_text = (pf_out / "evaluation-criteria.json").read_text(encoding="utf-8")
            self.assertEqual(pin_re.findall(ec_text), [], f"Frozen criteria must use bare capability names: {ec_text}")

            # Run eval-macrocycle-orthogonal-consensus@6 worker script on two orthogonal refolder cohorts (AF2 vs Boltz2)
            # sharing identical receptor + cyclic ligand coordinates -> promotable=1, direct RMSD ~ 0.0 A!
            st_cons = gemmi.read_structure(str(tp_out / "prepared-target.cif"))
            b_ch = gemmi.Chain("B")
            for idx, (rname, x_off) in enumerate([("ALA", 0.0), ("GLY", 3.8), ("VAL", 7.6), ("LEU", 3.8)], start=1):
                res_b = gemmi.Residue()
                res_b.name = rname
                res_b.seqid = gemmi.SeqId(idx, " ")
                y_off = 5.0 if idx != 4 else 8.8
                for aname, dx, dy in [("N", -0.6, 0.0), ("CA", 0.0, 0.0), ("C", 0.6, 0.2), ("O", 0.9, 0.8)]:
                    at = gemmi.Atom()
                    at.name = aname
                    at.element = gemmi.Element(aname[0])
                    at.pos = gemmi.Position(x_off + dx, y_off + dy, 4.0)
                    res_b.add_atom(at)
                b_ch.add_residue(res_b)
            st_cons[0].add_chain(b_ch)
            st_cons.setup_entities()
            st_cons.assign_subchains(force=True)
            c_cif = td_path / "complex_pose.cif"
            c_cif.write_text(st_cons.make_mmcif_document().as_string(), encoding="utf-8")
            c_sha = hashlib.sha256(c_cif.read_bytes()).hexdigest()

            ts_sha = hashlib.sha256((tp_out / "target-spec.json").read_bytes()).hexdigest()
            ec_sha = hashlib.sha256((pf_out / "evaluation-criteria.json").read_bytes()).hexdigest()

            def _make_refold_coh(path: Path, cap: str, fam: str):
                doc = gbe.build_cohort_v4(
                    job_id=f"gxj_{fam}",
                    capability=cap,
                    stage="validation",
                    architecture_family=fam,
                    stage_role="evaluation",
                    target_id="SYN_REC",
                    chemistry="head_to_tail_amide",
                    parent_lineage_chain=[{
                        "stage": "generation",
                        "stage_role": "generation",
                        "capability": "rfd4-macrocycle-design@2",
                        "architecture_family": "rfdiffusion",
                    }],
                    candidates=[{
                        "candidate_id": "mc_01",
                        "sequence": "AGVL",
                        "binder_chain": "B",
                        "target_chains": ["A"],
                        "states": [{
                            "member_id": "mc_01",
                            "state_id": "state_0",
                            "evaluation_id": f"eval_{fam}",
                            "files": [{
                                "artifact_ref": str(c_cif.name),
                                "sha256": c_sha,
                                "format": "mmcif",
                            }],
                            "chemical_identity": {
                                "confirmed": True,
                                "observed_sequence": "AGVL",
                                "target_spec_sha256": ts_sha,
                            },
                            "evaluation_lineage": {
                                "target_spec_sha256": ts_sha,
                                "evaluation_criteria_sha256": ec_sha,
                                "conformer_structure_sha256": c_sha,
                            },
                            "verdicts": {
                                "overall_verdict": "PROMOTABLE",
                                "passed_all": True,
                                "chemical_identity_verdict": "PASS",
                            },
                            "scores": [
                                {"metric": "complex_binder_pose_rmsd_angstrom", "value": 0.45, "unit": "angstrom"},
                            ],
                            "raw_measurements": {
                                "complex_binder_pose_rmsd_angstrom": 0.45,
                            },
                        }],
                    }],
                )
                path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

            p_coh = td_path / "af2_cohort.json"
            s_coh = td_path / "boltz2_cohort.json"
            _make_refold_coh(p_coh, "af2-macrocycle-cofold-eval@5", "alphafold2")
            _make_refold_coh(s_coh, "macrocycle-boltz2-cofold-eval@8", "boltz2")
            cons_out = td_path / "cons_out"
            cons_script = install_root / "org.gx.eval-cards.macrocycle/1.7.0/job-scripts/eval_macrocycle_orthogonal_consensus_v6.py"
            res_cons = subprocess.run(
                [sys.executable, "-I", "-B", str(cons_script),
                 "--primary-cohort", str(p_coh), "--secondary-cohort", str(s_coh),
                 "--primary-structure", str(c_cif), "--secondary-structure", str(c_cif),
                 "--target-spec", str(tp_out / "target-spec.json"),
                 "--evaluation-criteria", str(pf_out / "evaluation-criteria.json"),
                 "--out", str(cons_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_cons.returncode, 0, f"orthogonal-consensus@6 failed: {res_cons.stderr}\n{res_cons.stdout}")
            cv_doc = json.loads((cons_out / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(cv_doc["consensus_disposition"], "OBSERVED_NO_THRESHOLD", f"Unexpected consensus verdict: {cv_doc}")
            self.assertEqual(cv_doc["missing_requirements"], [])
            self.assertEqual(cv_doc["molecules"][0]["architectures_passing_orthogonal"], ["alphafold2", "boltz2"])
            self.assertAlmostEqual(float(cv_doc["direct_inter_model_ligand_rmsd_angstrom"]), 0.0, places=3)

            # Now freeze an explicit inter_model_consensus threshold (2.0 A) -> PROMOTABLE (promotable=1)!
            ec_with_thr = json.loads(ec_text)
            ec_with_thr.setdefault("dimensions", {})["inter_model_consensus"] = {"max_inter_model_rmsd_angstrom": 2.0}
            ec_thr_path = td_path / "criteria_with_inter_model_thr.json"
            ec_thr_path.write_text(json.dumps(ec_with_thr, indent=2) + "\n", encoding="utf-8")
            cons_out_2 = td_path / "cons_out_thr"
            res_cons_2 = subprocess.run(
                [sys.executable, "-I", "-B", str(cons_script),
                 "--primary-cohort", str(p_coh), "--secondary-cohort", str(s_coh),
                 "--primary-structure", str(c_cif), "--secondary-structure", str(c_cif),
                 "--target-spec", str(tp_out / "target-spec.json"),
                 "--evaluation-criteria", str(ec_thr_path),
                 "--out", str(cons_out_2)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_cons_2.returncode, 0, f"orthogonal-consensus@6 (with threshold) failed: {res_cons_2.stderr}")
            cv_doc_2 = json.loads((cons_out_2 / "consensus-verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(cv_doc_2["promotable"], 1, f"Expected PROMOTABLE with frozen threshold: {cv_doc_2}")
            self.assertEqual(cv_doc_2["consensus_disposition"], "CONSENSUS_PROMOTABLE")
            self.assertEqual(cv_doc_2["inter_model_rmsd_status"], "MET")

            # Verify eval-macrocycle-orthogonal-consensus@6 sanctioned sibling_job_output binding through real v6_jobs.bind_inputs
            arts = ArtifactService(conn)
            in_man = arts.make_input_manifest(namespace=f"{rid}/cons_in", run_id=rid, entries=[])
            def _seed_refold_job(job_id: str, cap_id: str, struct_name: str):
                coh_art = arts.publish_bytes(
                    namespace=f"{rid}/{job_id}", rel_path="cohort.json", run_id=rid,
                    kind="candidate_cohort", media_type="application/json",
                    data=b'{"schema":"gx.candidate_cohort/4","candidates":[]}',
                    origin="JOB_OUTPUT", job_id=job_id,
                )
                st_art = arts.publish_bytes(
                    namespace=f"{rid}/{job_id}", rel_path=struct_name, run_id=rid,
                    kind="structure_mmcif", media_type="chemical/x-mmcif",
                    data=f"data_{job_id}\n#\n".encode("utf-8"), origin="JOB_OUTPUT", job_id=job_id,
                )
                adm = {
                    "schema": "gx.execution-manifest.admission/1", "job_id": job_id, "run_id": rid,
                    "capability": {"id": cap_id, "version": "1", "sha256": "0" * 64},
                    "inputs": [], "input_manifest": {"artifact_ref": in_man.artifact_ref, "sha256": in_man.sha256},
                    "parameters": {},
                    "output_declarations": [
                        {"name": "cohort.json", "kind": "candidate_cohort", "nature": "model_prediction"},
                        {"name": struct_name, "kind": "structure_mmcif", "nature": "model_prediction"},
                    ],
                }
                adm_sha = ids.sha256_of_obj(adm)
                comp = {
                    "schema": "gx.execution-manifest.completion/1", "job_id": job_id, "run_id": rid, "status": "SUCCEEDED",
                    "admission_sha256": adm_sha, "logs": [],
                    "outputs": [
                        {"output_name": "cohort.json", "declaration_name": "cohort.json", "nature": "model_prediction",
                         "source_inputs": [], "artifact_ref": coh_art.artifact_ref, "kind": "candidate_cohort",
                         "sha256": coh_art.sha256, "runner_sha256": coh_art.sha256, "bytes": coh_art.bytes},
                        {"output_name": struct_name, "declaration_name": struct_name, "nature": "model_prediction",
                         "source_inputs": [], "artifact_ref": st_art.artifact_ref, "kind": "structure_mmcif",
                         "sha256": st_art.sha256, "runner_sha256": st_art.sha256, "bytes": st_art.bytes},
                    ],
                }
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                    "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                    "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at,finished_at,outcome_json) "
                    "VALUES(?,?,?,'1','env','SUCCEEDED',?,'{}','LOCAL',?,'{}','{}','APPLIED',30,'st','res','2026-12-14T00:00:00Z','2026-12-14T00:00:01Z',?)",
                    (job_id, rid, cap_id, f"idem_{job_id}", in_man.artifact_ref, ids.canonical_json({"outputs": comp["outputs"]})),
                )
                conn.execute(
                    "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
                    (job_id, ids.canonical_json(adm), adm_sha, ids.canonical_json(comp), ids.sha256_of_obj(comp)),
                )
                for art_obj, oname, mid in ((coh_art, "cohort.json", f"{job_id}_coh"), (st_art, struct_name, f"{job_id}_st")):
                    conn.execute(
                        "INSERT INTO p0_consumption_eligibility "
                        "(run_id, member_id, structure_sha256, downstream_purpose, job_id, artifact_ref, "
                        " cohort_artifact_ref, output_name, eligibility_status, reason, receipt_artifact_ref, "
                        " receipt_sha256, recorded_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, mid, art_obj.sha256, "general_downstream", job_id, art_obj.artifact_ref,
                         coh_art.artifact_ref, oname, "ELIGIBLE", "verified_test_seed", None, "1" * 64, "2026-12-14T00:00:02Z"),
                    )
                return coh_art, st_art

            c1, s1 = _seed_refold_job("gxj_cons_af2", "af2-macrocycle-cofold-eval", "refolded-complex.cif")
            c2, s2 = _seed_refold_job("gxj_cons_b2", "macrocycle-boltz2-cofold-eval", "passing-candidate.cif")
            conn.commit()

            cons_pkg, cons_manifest, cons_gm = _load_cap("org.gx.eval-cards.macrocycle/1.7.0", "eval-macrocycle-orthogonal-consensus@6")
            cons_method = {"manifest": cons_manifest, "bundle": {"manifest": cons_manifest}}
            bound_edges: dict = {}
            with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=cons_gm), \
                 mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                bound_map, _ = v6_jobs.bind_inputs(
                    conn, rid, "eval-macrocycle-orthogonal-consensus@6", cons_method,
                    [c1.artifact_ref, c2.artifact_ref], dict(cons_manifest["parameter_defaults"]),
                    writable=False,
                    visible_refs={c1.artifact_ref, s1.artifact_ref, c2.artifact_ref, s2.artifact_ref},
                    graph_inputs=[
                        {"input_index": 0, "source_artifact_ref": c1.artifact_ref, "upstream_node_id": "n_af2",
                         "consumption_path": "named_port", "upstream_output_name": "cohort.json"},
                        {"input_index": 1, "source_artifact_ref": c2.artifact_ref, "upstream_node_id": "n_b2",
                         "consumption_path": "named_port", "upstream_output_name": "cohort.json"},
                    ],
                    bound_edges=bound_edges,
                    input_edges=[
                        {"role": "primary_cohort", "ref": c1.artifact_ref, "seq": 0, "origin": "explicit"},
                        {"role": "secondary_cohort", "ref": c2.artifact_ref, "seq": 1, "origin": "explicit"},
                    ],
                )
            self.assertEqual(bound_map["primary_structure"], s1.artifact_ref)
            self.assertEqual(bound_map["secondary_structure"], s2.artifact_ref)
            self.assertEqual(bound_edges["primary_structure"].origin, "sibling_job_output")
            self.assertEqual(bound_edges["secondary_structure"].origin, "sibling_job_output")
            self.assertEqual(bound_edges["primary_structure"].upstream_output_name, "refolded-complex.cif")
            self.assertEqual(bound_edges["secondary_structure"].upstream_output_name, "passing-candidate.cif")

    # ------------------------------------------------------------------
    # 20. Codex G-278 P0 & P1 Contract Fixes (Single-Source Groups, Role-Scoped Sibling, Exact Lookup, Admission Budget)
    # ------------------------------------------------------------------
    def test_20_codex_g278_p0_p1_contract_fixes(self):
        from types import SimpleNamespace
        from gx_core import budgets as gx_budgets
        from gx_core.artifacts import ArtifactService
        from gx_core.capabilities import contract as capability_contract, registry, shipped
        from gx_core.errors import BudgetExceeded, SchemaInvalid, ScopeDenied
        from gx_core.jobs.service import JobService
        from gx_core.p0 import (
            atomic_select,
            capability_views,
            catalog_index,
            fault_triage,
            harness_policy,
            pi_method_scope,
            v6_goal,
            v6_jobs,
            v6_method_context,
            v62_catalog,
            version_routing,
        )
        from gx_core.plugins import catalog, catalog_invariants, loader
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        # 20a. P0 #1a: Explicit collection selection expanding plugin label tags shares the exact
        #      resolved group membership with pi_method_scope.freeze_groups & freeze_disabled,
        #      while independent capability_options stay outside the named collection.
        fake_installed = (
            {
                "capability_version": "signal@1",
                "provider": "org.sig@1.0.0",
                "portable_sha256": "1" * 64,
                "provider_sha256": "a" * 64,
                "collections": [],
                "cost_class": "local_cpu",
            },
            {
                "capability_version": "signal@2",
                "provider": "org.sig@2.0.0",
                "portable_sha256": "2" * 64,
                "provider_sha256": "b" * 64,
                "collections": ["alpha"],  # matched ONLY via package label!
                "cost_class": "local_cpu",
            },
            {
                "capability_version": "other@1",
                "provider": "org.other@1.0.0",
                "portable_sha256": "3" * 64,
                "provider_sha256": "c" * 64,
                "collections": [],
                "cost_class": "local_cpu",
            },
        )
        resolved_site = (["alpha"], {"alpha": {"org.sig@1.0.0": ["signal@1"]}}, {})
        spec_alpha = {
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "capability_collections": ["alpha"],
            "capability_options": [{
                "method": "other@1",
                "provider": "org.other@1.0.0",
                "digest": "3" * 64,
                "provider_digest": "c" * 64,
            }],
        }
        with mock.patch.object(catalog_index, "installed_methods", return_value=fake_installed):
            scope_dict, expanded_groups = capability_views._expand_scope_with_groups(spec_alpha, resolved_site=resolved_site)
        opt_methods = {row["method"] for row in scope_dict["capability_options"]}
        self.assertEqual(opt_methods, {"signal@1", "signal@2", "other@1"})
        groups = pi_method_scope.freeze_groups(scope_dict["capability_options"], [], collections=expanded_groups)
        self.assertEqual(groups["alpha"], ["signal@1", "signal@2"])
        self.assertNotIn("other@1", groups["alpha"])
        self.assertEqual(groups["*"], ["other@1", "signal@1", "signal@2"])
        disabled = pi_method_scope.freeze_disabled(["alpha"], None, groups)
        self.assertEqual(disabled, ["signal@1", "signal@2"])
        # Verify in real SQLite that active_options & pi_method_scope.require exclude BOTH @1 and @2 while keeping other@1
        study = _open_wave25_study(self, extra_spec={"capability_collections": ["public_sources"]})
        conn, rid = study.conn, study.run_id
        orig_row = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
        sim_inputs = dict(orig_row["inputs"])
        sim_inputs.update({
            "harness_policy": harness_policy.VERSION,
            "method_scope": scope_dict,
            "pi_method_groups": groups,
            "pi_disabled_capabilities": disabled,
        })
        orig_row["inputs"] = sim_inputs
        conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(orig_row), rid))
        conn.commit()
        active_opts = capability_views.active_options(conn, rid, sim_inputs)
        self.assertEqual(set(active_opts), {"other@1"})
        with self.assertRaises(ScopeDenied):
            pi_method_scope.require(conn, rid, "signal@1")
        with self.assertRaises(ScopeDenied):
            pi_method_scope.require(conn, rid, "signal@2")
        pi_method_scope.require(conn, rid, "other@1")

        # 20a-ext (Codex G-280 P0 #2): Explicitly pinning a release-listed OR package-label-matched
        # member of a selected collection keeps group disablement symmetric across [@3], [@1,@3], [@2,@3],
        # while a different provider without the label never gets tainted by label bleed!
        pin_sig1 = {"method": "signal@1", "provider": "org.sig@1.0.0", "digest": "1" * 64, "provider_digest": "a" * 64}
        pin_sig2 = {"method": "signal@2", "provider": "org.sig@2.0.0", "digest": "2" * 64, "provider_digest": "b" * 64}
        pin_other = {"method": "other@1", "provider": "org.other@1.0.0", "digest": "3" * 64, "provider_digest": "c" * 64}
        for pin_case_name, explicit_opts in (
            ("other_only", [pin_other]),
            ("release_plus_other", [pin_sig1, pin_other]),
            ("label_plus_other", [pin_sig2, pin_other]),
        ):
            spec_sym = {
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "capability_collections": ["alpha"],
                "capability_options": explicit_opts,
            }
            with mock.patch.object(catalog_index, "installed_methods", return_value=fake_installed):
                sc_sym, eg_sym = capability_views._expand_scope_with_groups(spec_sym, resolved_site=resolved_site)
            g_sym = pi_method_scope.freeze_groups(sc_sym["capability_options"], [], collections=eg_sym)
            self.assertEqual(g_sym["alpha"], ["signal@1", "signal@2"], pin_case_name)
            dis_sym = pi_method_scope.freeze_disabled(["alpha"], None, g_sym)
            self.assertEqual(dis_sym, ["signal@1", "signal@2"], pin_case_name)
            remaining_sym = {r["method"] for r in sc_sym["capability_options"]} - set(dis_sym)
            self.assertEqual(remaining_sym, {"other@1"}, pin_case_name)

        # Provider-mismatch anti-label-bleed check: org.sig.alt@2.0.0 offers signal@2 WITHOUT label 'alpha'
        fake_installed_alt = fake_installed + (
            {
                "capability_version": "signal@2",
                "provider": "org.sig.alt@2.0.0",
                "portable_sha256": "9" * 64,
                "provider_sha256": "f" * 64,
                "collections": [],
                "cost_class": "local_cpu",
            },
        )
        pin_sig2_alt = {"method": "signal@2", "provider": "org.sig.alt@2.0.0", "digest": "9" * 64, "provider_digest": "f" * 64}
        spec_bleed = {
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "capability_collections": ["alpha"],
            "capability_options": [pin_sig2_alt, pin_other],
        }
        with mock.patch.object(catalog_index, "installed_methods", return_value=fake_installed_alt):
            sc_bleed, eg_bleed = capability_views._expand_scope_with_groups(spec_bleed, resolved_site=resolved_site)
        g_bleed = pi_method_scope.freeze_groups(sc_bleed["capability_options"], [], collections=eg_bleed)
        self.assertEqual(g_bleed["alpha"], ["signal@1"])
        dis_bleed = pi_method_scope.freeze_disabled(["alpha"], None, g_bleed)
        self.assertEqual(dis_bleed, ["signal@1"])
        remaining_bleed = {r["method"] for r in sc_bleed["capability_options"]} - set(dis_bleed)
        self.assertEqual(remaining_bleed, {"signal@2", "other@1"})

        # 20b. P0 #1b: Legacy v1 site fallback stays faithful (does NOT union with release_collections),
        #      preserving `@2 / site_unique_default` instead of regressing to `selection_required`,
        #      and `{}` never triggers fallback.
        v1_site = {"alpha": {"org.sig@2.0.0": ["signal@2"]}}
        rel_cols = {"alpha": {"org.sig@1.0.0": ["signal@1"]}}
        v1_defs, v1_eff, _ = capability_views.resolve_site_collections(site=v1_site, release_collections=rel_cols)
        self.assertEqual(v1_defs, ["alpha"])
        self.assertEqual(v1_eff["alpha"], {"org.sig@2.0.0": ["signal@2"]})
        with mock.patch.object(capability_views, "resolve_site_collections", return_value=(v1_defs, v1_eff, {})):
            by_id = atomic_select._site_access_default_versions()
        self.assertEqual(by_id, {"signal": {"signal@2"}})
        legacy_scope = {
            "enabled": set(),
            "selectable": {"signal@1", "signal@2"},
            "disabled": set(),
            "is_banned": lambda _c: False,
            "pi_method_groups": None,
        }
        with mock.patch.object(capability_views, "resolve_site_collections", return_value=(v1_defs, v1_eff, {})):
            sel_v1, _, ref_v1, rec_v1 = version_routing.resolve_with_receipt("signal", legacy_scope)
        self.assertEqual(sel_v1, "signal@2")
        self.assertIsNone(ref_v1)
        self.assertEqual(rec_v1["resolution_source"], "site_unique_default")
        empty_defs, _, _ = capability_views.resolve_site_collections(site={}, release_collections=rel_cols)
        self.assertEqual(empty_defs, [])

        # 20c. P0 #2a & #2b: Role-scoped sibling_job_output precedence (explicit supplied=B not clobbered by
        #      sibling inferred=B), requested_deliveries 0 conflicts, dual-anchor non-interference, and
        #      unique-by-name-first digest verification.
        arts = ArtifactService(conn)
        in_man = arts.make_input_manifest(namespace=f"{rid}/g278_in", run_id=rid, entries=[])
        art_a = arts.publish_bytes(
            namespace=f"{rid}/g278_src", rel_path="anchor_a.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"a":1}',
            origin="JOB_OUTPUT", job_id="gxj_g278_src",
        )
        art_b = arts.publish_bytes(
            namespace=f"{rid}/g278_src", rel_path="out_b.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"b":2}',
            origin="JOB_OUTPUT", job_id="gxj_g278_src",
        )
        art_a_alt = arts.publish_bytes(
            namespace=f"{rid}/g278_src", rel_path="anchor_a_alt.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"a":"alt"}',
            origin="JOB_OUTPUT", job_id="gxj_g278_src",
        )
        art_a2 = arts.publish_bytes(
            namespace=f"{rid}/g278_src2", rel_path="anchor_a2.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"a":2}',
            origin="JOB_OUTPUT", job_id="gxj_g278_src2",
        )
        art_b2 = arts.publish_bytes(
            namespace=f"{rid}/g278_src2", rel_path="dup_b2.json", run_id=rid,
            kind="json_artifact", media_type="application/json", data=b'{"b":22}',
            origin="JOB_OUTPUT", job_id="gxj_g278_src2",
        )

        def _seed_job(jid: str, outputs_list: list[dict]):
            adm = {
                "schema": "gx.execution-manifest.admission/1", "job_id": jid, "run_id": rid,
                "capability": {"id": "src-neutral", "version": "1", "sha256": "0" * 64},
                "inputs": [], "input_manifest": {"artifact_ref": in_man.artifact_ref, "sha256": in_man.sha256},
                "parameters": {},
                "output_declarations": [{"name": o["output_name"], "kind": o["kind"], "nature": "model_prediction"} for o in outputs_list],
            }
            adm_sha = ids.sha256_of_obj(adm)
            comp = {
                "schema": "gx.execution-manifest.completion/1", "job_id": jid, "run_id": rid,
                "status": "SUCCEEDED", "admission_sha256": adm_sha, "logs": [], "outputs": outputs_list,
            }
            conn.execute(
                "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,"
                "submit_intent_json,scheduler_kind,input_manifest_ref,resources_json,preflight_json,"
                "side_effect_status,timeout_seconds,staging_ref,reservation_ref,created_at,finished_at,outcome_json) "
                "VALUES(?,?,?,'1','env','SUCCEEDED',?,'{}','LOCAL',?,'{}','{}','APPLIED',30,'st','res','2026-12-14T00:00:00Z','2026-12-14T00:00:01Z',?)",
                (jid, rid, "src-neutral", f"idem_{jid}", in_man.artifact_ref, ids.canonical_json({"outputs": outputs_list})),
            )
            conn.execute(
                "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
                (jid, ids.canonical_json(adm), adm_sha, ids.canonical_json(comp), ids.sha256_of_obj(comp)),
            )

        _seed_job("gxj_g278_src", [
            {"output_name": "anchor_a.json", "declaration_name": "anchor_a.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_a.artifact_ref, "kind": "json_artifact", "sha256": art_a.sha256, "runner_sha256": art_a.sha256, "bytes": art_a.bytes},
            {"output_name": "anchor_a_alt.json", "declaration_name": "anchor_a_alt.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_a_alt.artifact_ref, "kind": "json_artifact", "sha256": art_a_alt.sha256, "runner_sha256": art_a_alt.sha256, "bytes": art_a_alt.bytes},
            {"output_name": "out_b.json", "declaration_name": "out_b.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_b.artifact_ref, "kind": "json_artifact", "sha256": art_b.sha256, "runner_sha256": art_b.sha256, "bytes": art_b.bytes},
        ])
        # Second job with duplicate-name one-good-one-corrupt output for unique-first digest verification
        _seed_job("gxj_g278_src2", [
            {"output_name": "anchor_a2.json", "declaration_name": "anchor_a2.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_a2.artifact_ref, "kind": "json_artifact", "sha256": art_a2.sha256, "runner_sha256": art_a2.sha256, "bytes": art_a2.bytes},
            {"output_name": "dup.json", "declaration_name": "dup.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_b2.artifact_ref, "kind": "json_artifact", "sha256": art_b2.sha256, "runner_sha256": "0" * 64, "bytes": art_b2.bytes},
            {"output_name": "dup.json", "declaration_name": "dup.json", "nature": "model_prediction", "source_inputs": [],
             "artifact_ref": art_b2.artifact_ref, "kind": "json_artifact", "sha256": art_b2.sha256, "runner_sha256": art_b2.sha256, "bytes": art_b2.bytes},
        ])
        conn.commit()

        # Unique-by-name-first check: duplicate output_name (one corrupted, one valid) MUST fail as ambiguous!
        ctx_dup = v6_method_context.MethodContext(
            conn, rid, [art_a2.artifact_ref],
            visible_refs={art_a2.artifact_ref, art_b2.artifact_ref},
        )
        with self.assertRaises(SchemaInvalid) as err_dup:
            ctx_dup.sibling_job_output(art_a2.artifact_ref, "dup.json", role="dup_slot")
        self.assertEqual(err_dup.exception.details["reason"], "missing_or_ambiguous_sibling_output")

        # Neutral 3-role method: anchor=A, supplied=B (explicit!), inferred=B (derived via sibling_job_output from A)
        neutral_manifest = {
            "capability_id": "neutral",
            "version": "1",
            "entry": {"argv_template": ["{env.python}", "run.py", "--a", "{in.anchor}", "--s", "{in.supplied}", "--i", "{in.inferred}"]},
            "input_roles": {
                "anchor": {"media_type": "application/json", "accepts": "JSON anchor"},
                "supplied": {"media_type": "application/json", "accepts": "JSON supplied"},
                "inferred": {"media_type": "application/json", "accepts": "JSON inferred"},
            },
            "outputs": [{"name": "out.json", "kind": "json_artifact"}],
            "method_card": {"method": {"summary": "neutral"}, "limitations": []},
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {"inferred": {"authorized_lookup": True}},
                }
            },
        }
        neutral_method = {"manifest": neutral_manifest, "bundle": {"manifest": neutral_manifest}}
        def _bind_neutral(c, cap, refs, params):
            if len(refs) == 3:
                return {"anchor": refs[0], "supplied": refs[1], "inferred": refs[2]}, params
            inf = c.sibling_job_output(refs[0], "out_b.json", role="inferred")
            return {"anchor": refs[0], "supplied": refs[1], "inferred": inf}, params

        g_in_short = [
            {"input_index": 0, "source_artifact_ref": art_a.artifact_ref, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None},
            {"input_index": 1, "source_artifact_ref": art_b.artifact_ref, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None},
        ]
        short_edges: dict = {}
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_neutral, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            b_short, _ = v6_jobs.bind_inputs(
                conn, rid, "neutral@1", neutral_method,
                [art_a.artifact_ref, art_b.artifact_ref], {}, writable=False,
                visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                graph_inputs=g_in_short, bound_edges=short_edges,
                input_edges=[
                    {"role": "anchor", "ref": art_a.artifact_ref, "seq": 0, "origin": "explicit"},
                    {"role": "supplied", "ref": art_b.artifact_ref, "seq": 1, "origin": "explicit"},
                ],
            )
        self.assertEqual(b_short, {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref, "inferred": art_b.artifact_ref})
        # Explicit supplied keeps input_index=1 & explicit origin (NOT clobbered!)
        self.assertEqual(short_edges["supplied"].input_index, 1)
        self.assertIsNone(short_edges["supplied"].origin)
        self.assertEqual(short_edges["supplied"].consumption_path, "direct_artifact_ref")
        # Inferred carries full sibling_job_output provenance including anchor_ref & job_id!
        self.assertEqual(short_edges["inferred"].origin, "sibling_job_output")
        self.assertEqual(short_edges["inferred"].consumption_path, "sibling_job_output")
        self.assertEqual(short_edges["inferred"].upstream_output_name, "out_b.json")
        self.assertEqual(short_edges["inferred"].sibling_anchor_ref, art_a.artifact_ref)
        self.assertEqual(short_edges["inferred"].sibling_job_id, "gxj_g278_src")
        # requested_deliveries returns ZERO conflicts on the shorthand form!
        req_resolved, req_conflicts = fault_triage.requested_deliveries(
            {"inputs": [art_a.artifact_ref, art_b.artifact_ref], "input_role_order": ["anchor", "supplied"]},
            {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref},
            [art_a.artifact_ref, art_b.artifact_ref],
            b_short,
            g_in_short,
            short_edges,
        )
        self.assertEqual(req_conflicts, [], f"Expected zero requested_deliveries conflicts, got {req_conflicts}")
        self.assertEqual(req_resolved, {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref})

        # Two distinct anchors resolving the SAME target artifact B onto two distinct roles preserve both!
        ctx_dual = v6_method_context.MethodContext(
            conn, rid, [art_a.artifact_ref, art_a_alt.artifact_ref],
            visible_refs={art_a.artifact_ref, art_a_alt.artifact_ref, art_b.artifact_ref},
        )
        r1 = ctx_dual.sibling_job_output(art_a.artifact_ref, "out_b.json", role="inf1")
        r2 = ctx_dual.sibling_job_output(art_a_alt.artifact_ref, "out_b.json", role="inf2")
        self.assertEqual((r1, r2), (art_b.artifact_ref, art_b.artifact_ref))
        self.assertEqual(ctx_dual.sibling_lookups_by_role["inf1"]["anchor_ref"], art_a.artifact_ref)
        self.assertEqual(ctx_dual.sibling_lookups_by_role["inf1"]["job_id"], "gxj_g278_src")
        self.assertEqual(ctx_dual.sibling_lookups_by_role["inf2"]["anchor_ref"], art_a_alt.artifact_ref)
        self.assertEqual(ctx_dual.sibling_lookups_by_role["inf2"]["job_id"], "gxj_g278_src")

        # 20c-ext (Codex G-280 P0 #1): Real two-stage preflight -> _sync_authorized_lookup_spec -> compile re-bind
        # preserves full sibling_job_output provenance triplet (and input_index=None) on BOTH named and positional
        # specs, keeps explicit supplied at input_index=1 (direct_artifact_ref) with 0 requested_deliveries conflicts,
        # and keeps dual sibling anchors resolving the same artifact B independent across compile re-bind!
        for mode_name, base_spec in (
            ("named", {
                "inputs": [art_a.artifact_ref, art_b.artifact_ref],
                "input_role_order": ["anchor", "supplied"],
                "input_edges": [
                    {"role": "anchor", "ref": art_a.artifact_ref, "seq": 0, "origin": "explicit"},
                    {"role": "supplied", "ref": art_b.artifact_ref, "seq": 1, "origin": "explicit"},
                ],
            }),
            ("positional", {
                "inputs": [art_a.artifact_ref, art_b.artifact_ref],
            }),
        ):
            spec_rt = copy.deepcopy(base_spec)
            pf_edges: dict = {}
            with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_neutral, validate=None, science_contract=None)), \
                 mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                b_pf, _ = v6_jobs.bind_inputs(
                    conn, rid, "neutral@1", neutral_method,
                    spec_rt["inputs"], {}, writable=False,
                    visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                    bound_edges=pf_edges,
                    input_role_order=spec_rt.get("input_role_order"),
                    input_edges=spec_rt.get("input_edges"),
                )
            pf_origins = {r: (e.origin or "explicit") for r, e in pf_edges.items()}
            v6_jobs._sync_authorized_lookup_spec(spec_rt, neutral_manifest, b_pf, pf_origins, bound_edges=pf_edges)
            self.assertEqual(spec_rt["inputs"], [art_a.artifact_ref, art_b.artifact_ref, art_b.artifact_ref], mode_name)
            self.assertEqual(spec_rt["input_role_order"], ["anchor", "supplied", "inferred"], mode_name)
            self.assertEqual(v6_jobs._ports(spec_rt), {}, mode_name)  # No Repeated graph input error!
            # Now run compile-time re-bind with the 3-input synced spec (plugin takes len(refs)==3 branch, NO re-query!)
            g_in_synced = [
                {"input_index": i, "source_artifact_ref": r, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}
                for i, r in enumerate(spec_rt["inputs"])
            ]
            comp_edges: dict = {}
            with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_neutral, validate=None, science_contract=None)), \
                 mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                b_comp, _ = v6_jobs.bind_inputs(
                    conn, rid, "neutral@1", neutral_method,
                    spec_rt["inputs"], {}, writable=True,
                    visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                    graph_inputs=g_in_synced, bound_edges=comp_edges,
                    input_role_order=spec_rt.get("input_role_order"),
                    input_edges=spec_rt.get("input_edges"),
                )
            self.assertEqual(b_comp, {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref, "inferred": art_b.artifact_ref}, mode_name)
            self.assertEqual(comp_edges["anchor"].input_index, 0, mode_name)
            self.assertEqual(comp_edges["supplied"].input_index, 1, mode_name)
            self.assertIsNone(comp_edges["supplied"].origin, mode_name)
            self.assertEqual(comp_edges["supplied"].consumption_path, "direct_artifact_ref", mode_name)
            self.assertIsNone(comp_edges["inferred"].input_index, mode_name)
            self.assertEqual(comp_edges["inferred"].origin, "sibling_job_output", mode_name)
            self.assertEqual(comp_edges["inferred"].consumption_path, "sibling_job_output", mode_name)
            self.assertEqual(comp_edges["inferred"].sibling_anchor_ref, art_a.artifact_ref, mode_name)
            self.assertEqual(comp_edges["inferred"].sibling_job_id, "gxj_g278_src", mode_name)
            self.assertEqual(comp_edges["inferred"].upstream_output_name, "out_b.json", mode_name)
            req_r2, req_c2 = fault_triage.requested_deliveries(
                spec_rt,
                {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref},
                spec_rt["inputs"],
                v6_jobs._ports(spec_rt),
                g_in_synced,
                comp_edges,
            )
            self.assertEqual(req_c2, [], f"{mode_name}: unexpected requested_deliveries conflicts {req_c2}")
            self.assertEqual(req_r2, {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref}, mode_name)

        # Dual-anchor preflight -> sync -> compile re-bind (same B from A and A_alt stays independent!)
        dual_manifest = {
            "capability_id": "neutral-dual",
            "version": "1",
            "entry": {"argv_template": [
                "{env.python}", "run.py",
                "--a1", "{in.anchor1}", "--a2", "{in.anchor2}", "--i1", "{in.inf1}", "--i2", "{in.inf2}",
            ]},
            "input_roles": {
                "anchor1": {"media_type": "application/json", "accepts": "a1"},
                "anchor2": {"media_type": "application/json", "accepts": "a2"},
                "inf1": {"media_type": "application/json", "accepts": "i1"},
                "inf2": {"media_type": "application/json", "accepts": "i2"},
            },
            "outputs": [{"name": "out.json", "kind": "json_artifact"}],
            "method_card": {"method": {"summary": "dual"}, "limitations": []},
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {
                        "inf1": {"authorized_lookup": True},
                        "inf2": {"authorized_lookup": True},
                    }
                }
            },
        }
        dual_method = {"manifest": dual_manifest, "bundle": {"manifest": dual_manifest}}
        def _bind_dual(c, cap, refs, params):
            if len(refs) == 4:
                return {"anchor1": refs[0], "anchor2": refs[1], "inf1": refs[2], "inf2": refs[3]}, params
            i1 = c.sibling_job_output(refs[0], "out_b.json", role="inf1")
            i2 = c.sibling_job_output(refs[1], "out_b.json", role="inf2")
            return {"anchor1": refs[0], "anchor2": refs[1], "inf1": i1, "inf2": i2}, params

        dual_spec = {"inputs": [art_a.artifact_ref, art_a_alt.artifact_ref]}
        dual_pf_edges: dict = {}
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_dual, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            b_dpf, _ = v6_jobs.bind_inputs(
                conn, rid, "neutral-dual@1", dual_method,
                dual_spec["inputs"], {}, writable=False,
                visible_refs={art_a.artifact_ref, art_a_alt.artifact_ref, art_b.artifact_ref},
                bound_edges=dual_pf_edges,
            )
        v6_jobs._sync_authorized_lookup_spec(
            dual_spec, dual_manifest, b_dpf,
            {r: (e.origin or "explicit") for r, e in dual_pf_edges.items()},
            bound_edges=dual_pf_edges,
        )
        g_dual = [
            {"input_index": i, "source_artifact_ref": r, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}
            for i, r in enumerate(dual_spec["inputs"])
        ]
        dual_comp_edges: dict = {}
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_dual, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            v6_jobs.bind_inputs(
                conn, rid, "neutral-dual@1", dual_method,
                dual_spec["inputs"], {}, writable=True,
                visible_refs={art_a.artifact_ref, art_a_alt.artifact_ref, art_b.artifact_ref},
                graph_inputs=g_dual, bound_edges=dual_comp_edges,
                input_role_order=dual_spec["input_role_order"],
                input_edges=dual_spec["input_edges"],
            )
        self.assertEqual(dual_comp_edges["inf1"].sibling_anchor_ref, art_a.artifact_ref)
        self.assertEqual(dual_comp_edges["inf2"].sibling_anchor_ref, art_a_alt.artifact_ref)
        self.assertEqual(dual_comp_edges["inf1"].sibling_job_id, "gxj_g278_src")
        self.assertEqual(dual_comp_edges["inf2"].sibling_job_id, "gxj_g278_src")
        self.assertIsNone(dual_comp_edges["inf1"].input_index)
        self.assertIsNone(dual_comp_edges["inf2"].input_index)
        self.assertEqual(dual_comp_edges["inf1"].consumption_path, "sibling_job_output")
        self.assertEqual(dual_comp_edges["inf2"].consumption_path, "sibling_job_output")

        # 20c-mid (Codex G-282 §1): Swapped slot order [anchor, inferred, supplied] where middle slot
        # `inferred` is authorized_lookup and omitted in BOTH named & positional [A, B] calls:
        # positional & named produce IDENTICAL synced specs and final binding edges (inferred carries
        # A/J/out_b.json with input_index=None; supplied preserves seq=1, direct_artifact_ref, 0 conflicts).
        mid_manifest = {
            "capability_id": "neutral-mid",
            "version": "1",
            "entry": {"argv_template": [
                "{env.python}", "run.py", "--a", "{in.anchor}", "--i", "{in.inferred}", "--s", "{in.supplied}",
            ]},
            "input_roles": {
                "anchor": {"media_type": "application/json", "accepts": "a"},
                "inferred": {"media_type": "application/json", "accepts": "i"},
                "supplied": {"media_type": "application/json", "accepts": "s"},
            },
            "outputs": [{"name": "out.json", "kind": "json_artifact"}],
            "method_card": {"method": {"summary": "mid"}, "limitations": []},
            "applicable_domain": {"gx.method_contract/1": {"input_slots": {"inferred": {"authorized_lookup": True}}}},
        }
        mid_method = {"manifest": mid_manifest, "bundle": {"manifest": mid_manifest}}
        def _bind_mid(c, cap, refs, params):
            inf = refs[1] if len(refs) == 3 else c.sibling_job_output(refs[0], "out_b.json", role="inferred")
            return {"anchor": refs[0], "inferred": inf, "supplied": refs[-1]}, params

        mid_records = {}
        for mode_name, base_mid in (
            ("named", {
                "inputs": [art_a.artifact_ref, art_b.artifact_ref],
                "input_role_order": ["anchor", "supplied"],
                "input_edges": [
                    {"role": "anchor", "ref": art_a.artifact_ref, "seq": 0, "origin": "explicit"},
                    {"role": "supplied", "ref": art_b.artifact_ref, "seq": 1, "origin": "explicit"},
                ],
            }),
            ("positional", {"inputs": [art_a.artifact_ref, art_b.artifact_ref]}),
        ):
            spec_mid = copy.deepcopy(base_mid)
            pf_mid: dict = {}
            with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_mid, validate=None, science_contract=None)), \
                 mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                b_mpf, _ = v6_jobs.bind_inputs(
                    conn, rid, "neutral-mid@1", mid_method,
                    spec_mid["inputs"], {}, writable=False,
                    visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                    bound_edges=pf_mid,
                    input_role_order=spec_mid.get("input_role_order"),
                    input_edges=spec_mid.get("input_edges"),
                )
            v6_jobs._sync_authorized_lookup_spec(
                spec_mid, mid_manifest, b_mpf,
                {r: (e.origin or "explicit") for r, e in pf_mid.items()},
                bound_edges=pf_mid,
            )
            self.assertEqual(spec_mid["input_role_order"], ["anchor", "inferred", "supplied"], mode_name)
            self.assertEqual([e["seq"] for e in spec_mid["input_edges"]], [0, -1, 1], mode_name)
            g_mid = [
                {"input_index": i, "source_artifact_ref": r, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}
                for i, r in enumerate(spec_mid["inputs"])
            ]
            comp_mid: dict = {}
            with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_mid, validate=None, science_contract=None)), \
                 mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                v6_jobs.bind_inputs(
                    conn, rid, "neutral-mid@1", mid_method,
                    spec_mid["inputs"], {}, writable=True,
                    visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                    graph_inputs=g_mid, bound_edges=comp_mid,
                    input_role_order=spec_mid["input_role_order"],
                    input_edges=spec_mid["input_edges"],
                )
            self.assertEqual(comp_mid["inferred"].consumption_path, "sibling_job_output", mode_name)
            self.assertEqual(comp_mid["inferred"].origin, "sibling_job_output", mode_name)
            self.assertIsNone(comp_mid["inferred"].input_index, mode_name)
            self.assertEqual(comp_mid["inferred"].sibling_anchor_ref, art_a.artifact_ref, mode_name)
            self.assertEqual(comp_mid["inferred"].sibling_job_id, "gxj_g278_src", mode_name)
            self.assertEqual(comp_mid["inferred"].upstream_output_name, "out_b.json", mode_name)
            self.assertEqual(comp_mid["supplied"].consumption_path, "direct_artifact_ref", mode_name)
            self.assertIsNone(comp_mid["supplied"].origin, mode_name)
            _, mid_conflicts = fault_triage.requested_deliveries(
                spec_mid, {"anchor": art_a.artifact_ref, "supplied": art_b.artifact_ref},
                spec_mid["inputs"], v6_jobs._ports(spec_mid), g_mid, comp_mid,
            )
            self.assertEqual(mid_conflicts, [], mode_name)
            mid_records[mode_name] = (spec_mid, {r: e.record() for r, e in comp_mid.items()})
        self.assertEqual(mid_records["named"], mid_records["positional"])

        # 20c-def (Codex G-283, G-284, G-285): Parameterize over BOTH slot orders (`tail_default` &
        # `mid_default`) AND BOTH binding styles (`direct_refs` & `ctx.bind_slots`), verifying `refs`
        # AND `ctx.inputs` share the exact same callback view (`[A, A, B]` on `mid_default`, `[A, B]`
        # on `tail_default`), explicit `seq` set == {0}, `copy` inherits `anchor` at graph index 0,
        # `inferred` retains `A/J/out_b.json` with `input_index=None`, and full explicit preserves copy!
        for order_tag, slot_seq in (
            ("tail_default", ("anchor", "inferred", "copy")),
            ("mid_default", ("anchor", "copy", "inferred")),
        ):
            argv_toks = ["{env.python}", "run.py"]
            for sname in slot_seq:
                argv_toks.extend([f"--{sname[0]}", "{in." + sname + "}"])
            copy_manifest = {
                "capability_id": f"neutral-copy-{order_tag}",
                "version": "1",
                "entry": {"argv_template": argv_toks},
                "input_roles": {sname: {"media_type": "application/json", "accepts": sname} for sname in slot_seq},
                "outputs": [{"name": "out.json", "kind": "json_artifact"}],
                "method_card": {"method": {"summary": f"copy {order_tag}"}, "limitations": []},
                "applicable_domain": {
                    "gx.method_contract/1": {
                        "input_slots": {
                            "inferred": {"authorized_lookup": True},
                            "copy": {"default_from": "anchor"},
                        }
                    }
                },
            }
            copy_method = {"manifest": copy_manifest, "bundle": {"manifest": copy_manifest}}

            for style_tag in ("direct_refs", "bind_slots"):
                observed_views: list[tuple[list[str], list[str]]] = []

                def _make_bind_copy(tag: str, style: str, obs_list: list):
                    def _bc(c, cap, refs, params):
                        obs_list.append(([str(x) for x in refs], [str(x) for x in c.inputs]))
                        if style == "direct_refs":
                            if tag == "tail_default":
                                inf = refs[1] if len(refs) >= 2 else c.sibling_job_output(refs[0], "out_b.json", role="inferred")
                                cpy = refs[2] if len(refs) == 3 else refs[0]
                            else:
                                cpy = refs[1] if len(refs) >= 2 else refs[0]
                                inf = refs[2] if len(refs) == 3 else c.sibling_job_output(refs[0], "out_b.json", role="inferred")
                            return {"anchor": refs[0], "inferred": inf, "copy": cpy}, params
                        if tag == "tail_default":
                            roles_by_len = {1: ("anchor",), 2: ("anchor", "inferred"), 3: ("anchor", "inferred", "copy")}[len(refs)]
                        else:
                            roles_by_len = {1: ("anchor",), 2: ("anchor", "inferred"), 3: ("anchor", "copy", "inferred")}[len(refs)]
                        b = c.bind_slots({r: i for i, r in enumerate(roles_by_len)})
                        if "copy" not in b:
                            b["copy"] = b["anchor"]
                        if "inferred" not in b:
                            b["inferred"] = c.sibling_job_output(b["anchor"], "out_b.json", role="inferred")
                        return b, params
                    return _bc

                _bind_copy = _make_bind_copy(order_tag, style_tag, observed_views)
                case_lbl = f"{order_tag}:{style_tag}"

                # (a) Short call [A] with default_from + sibling_job_output -> sync keeps explicit seq={0}, inputs=[A, B]
                spec_cp = {"inputs": [art_a.artifact_ref]}
                pf_cp: dict = {}
                with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_copy, validate=None, science_contract=None)), \
                     mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                    b_cpf, _ = v6_jobs.bind_inputs(
                        conn, rid, f"neutral-copy-{order_tag}@1", copy_method,
                        spec_cp["inputs"], {}, writable=False,
                        visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                        bound_edges=pf_cp,
                    )
                self.assertEqual(pf_cp["copy"].origin, "default_from:anchor", case_lbl)
                self.assertEqual(pf_cp["inferred"].origin, "sibling_job_output", case_lbl)
                v6_jobs._sync_authorized_lookup_spec(
                    spec_cp, copy_manifest, b_cpf,
                    {r: (e.origin or "explicit") for r, e in pf_cp.items()},
                    bound_edges=pf_cp,
                )
                self.assertEqual(spec_cp["inputs"], [art_a.artifact_ref, art_b.artifact_ref], case_lbl)
                self.assertEqual(spec_cp["input_role_order"], ["anchor", "inferred"], case_lbl)
                self.assertEqual({e["seq"] for e in spec_cp["input_edges"] if e.get("origin", "explicit") == "explicit"}, {0}, case_lbl)
                g_cp = [
                    {"input_index": i, "source_artifact_ref": r, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}
                    for i, r in enumerate(spec_cp["inputs"])
                ]
                observed_views.clear()
                comp_cp: dict = {}
                with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_copy, validate=None, science_contract=None)), \
                     mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                    v6_jobs.bind_inputs(
                        conn, rid, f"neutral-copy-{order_tag}@1", copy_method,
                        spec_cp["inputs"], {}, writable=True,
                        visible_refs={art_a.artifact_ref, art_b.artifact_ref},
                        graph_inputs=g_cp, bound_edges=comp_cp,
                        input_role_order=spec_cp["input_role_order"],
                        input_edges=spec_cp["input_edges"],
                    )
                seen_refs, seen_ctx_inputs = observed_views[-1]
                expected_view = (
                    [art_a.artifact_ref, art_a.artifact_ref, art_b.artifact_ref]
                    if order_tag == "mid_default"
                    else [art_a.artifact_ref, art_b.artifact_ref]
                )
                self.assertEqual(seen_refs, expected_view, case_lbl)
                self.assertEqual(seen_ctx_inputs, expected_view, case_lbl)
                self.assertEqual(comp_cp["copy"].origin, "default_from:anchor", case_lbl)
                self.assertEqual(comp_cp["copy"].input_index, 0, case_lbl)
                self.assertEqual(comp_cp["copy"].artifact_ref, art_a.artifact_ref, case_lbl)
                self.assertEqual(comp_cp["inferred"].origin, "sibling_job_output", case_lbl)
                self.assertEqual(comp_cp["inferred"].consumption_path, "sibling_job_output", case_lbl)
                self.assertIsNone(comp_cp["inferred"].input_index, case_lbl)
                self.assertEqual(comp_cp["inferred"].sibling_anchor_ref, art_a.artifact_ref, case_lbl)
                self.assertEqual(comp_cp["inferred"].sibling_job_id, "gxj_g278_src", case_lbl)
                self.assertEqual(comp_cp["inferred"].upstream_output_name, "out_b.json", case_lbl)

                # (c) Full explicit controls (both distinct C and same-value A at explicit copy position!)
                for copy_ref in (art_a_alt.artifact_ref, art_a.artifact_ref):
                    full_refs = (
                        [art_a.artifact_ref, art_b.artifact_ref, copy_ref]
                        if order_tag == "tail_default"
                        else [art_a.artifact_ref, copy_ref, art_b.artifact_ref]
                    )
                    expected_copy_idx = 2 if order_tag == "tail_default" else 1
                    g_full = [
                        {"input_index": i, "source_artifact_ref": r, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}
                        for i, r in enumerate(full_refs)
                    ]
                    full_edges: dict = {}
                    with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_copy, validate=None, science_contract=None)), \
                         mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
                        v6_jobs.bind_inputs(
                            conn, rid, f"neutral-copy-{order_tag}@1", copy_method,
                            full_refs, {}, writable=False,
                            visible_refs={art_a.artifact_ref, art_b.artifact_ref, art_a_alt.artifact_ref},
                            graph_inputs=g_full, bound_edges=full_edges,
                        )
                    self.assertIsNone(full_edges["copy"].origin, case_lbl)
                    self.assertEqual(full_edges["copy"].input_index, expected_copy_idx, case_lbl)
                    self.assertEqual(full_edges["copy"].artifact_ref, copy_ref, case_lbl)

        # (b) default_from-only [A] (no sibling lookup)
        defonly_manifest = {
            "capability_id": "neutral-defonly",
            "version": "1",
            "entry": {"argv_template": ["{env.python}", "run.py", "--a", "{in.anchor}", "--c", "{in.copy}"]},
            "input_roles": {
                "anchor": {"media_type": "application/json", "accepts": "a"},
                "copy": {"media_type": "application/json", "accepts": "c"},
            },
            "outputs": [{"name": "out.json", "kind": "json_artifact"}],
            "method_card": {"method": {"summary": "defonly"}, "limitations": []},
            "applicable_domain": {"gx.method_contract/1": {"input_slots": {"copy": {"default_from": "anchor"}}}},
        }
        defonly_method = {"manifest": defonly_manifest, "bundle": {"manifest": defonly_manifest}}
        def _bind_defonly(c, cap, refs, params):
            return {"anchor": refs[0], "copy": refs[1] if len(refs) == 2 else refs[0]}, params
        do_edges: dict = {}
        g_do = [{"input_index": 0, "source_artifact_ref": art_a.artifact_ref, "upstream_node_id": None, "consumption_path": "direct_artifact_ref", "upstream_output_name": None}]
        with mock.patch("gx_core.p0.v6_jobs.goal_plugins.method", return_value=SimpleNamespace(bind=_bind_defonly, validate=None, science_contract=None)), \
             mock.patch("gx_core.p0.v6_jobs.goal_plugins.catalog", return_value=[]):
            v6_jobs.bind_inputs(
                conn, rid, "neutral-defonly@1", defonly_method,
                [art_a.artifact_ref], {}, writable=False,
                visible_refs={art_a.artifact_ref},
                graph_inputs=g_do, bound_edges=do_edges,
            )
        self.assertIsNone(do_edges["anchor"].origin)
        self.assertEqual(do_edges["anchor"].input_index, 0)
        self.assertEqual(do_edges["copy"].origin, "default_from:anchor")
        self.assertEqual(do_edges["copy"].input_index, 0)

        # 20d. P1 #3a & #3b: Default card real version_facts (`version_status="verified_default"`, NO
        #      `verified_default_version` field) computes consistent `differs_from_catalog_default`,
        #      and exact `(reference, provider)` lookup loads archived providers cleanly.
        scope_v1_only = {
            "enabled": set(), "selectable": {"sig@1"}, "disabled": set(),
            "is_banned": lambda _c: False, "unavailable": set(),
        }
        routing_v2 = {
            "sig": {
                "compatibility_confirmed": True,
                "verified_versions": ["sig@2", "sig@1"],
                "default_when_flag_off": "sig@2",
            }
        }
        orig_res = version_routing.resolve_with_receipt
        orig_fam = version_routing.family_declaration
        with mock.patch("gx_core.p0.atomic_select.authorized_scope", return_value=scope_v1_only), \
             mock.patch.object(version_routing, "family_declaration", side_effect=lambda f, **kw: orig_fam(f, **{**kw, "routing_overrides": routing_v2})), \
             mock.patch.object(version_routing, "resolve_with_receipt", side_effect=lambda cap, sc, **kw: orig_res(cap, sc, **{**kw, "routing_overrides": routing_v2})):
            prev_default_card = catalog_index._detail_dispatch_preview(
                conn, rid, "run",
                {"kind": "method", "reference": "sig@2"},
                {"version_status": "verified_default"},  # real default card omits verified_default_version!
            )
            prev_v1_card = catalog_index._detail_dispatch_preview(
                conn, rid, "run",
                {"kind": "method", "reference": "sig@1"},
                {"version_status": "verified_fallback", "verified_default_version": "sig@2"},
            )
        self.assertEqual(prev_default_card["bare_resolved_capability"], "sig@1")
        self.assertEqual(prev_v1_card["bare_resolved_capability"], "sig@1")
        self.assertTrue(prev_default_card["differs_from_catalog_default"])
        self.assertTrue(prev_v1_card["differs_from_catalog_default"])

        # Exact-ref archived lookup check: active + archived providers sharing exact capability & digest
        active_cards = {("sig@1", "1" * 64, "org.active@1.0.0"): {}}
        self.assertFalse(catalog_index._exact_ref_needs_archived(active_cards, "sig", provider=None))
        self.assertFalse(catalog_index._exact_ref_needs_archived(active_cards, "sig@1", provider="org.active@1.0.0"))
        self.assertTrue(catalog_index._exact_ref_needs_archived(active_cards, "sig@1", provider="org.archived@1.0.0"))
        self.assertTrue(catalog_index._exact_ref_needs_archived(active_cards, "sig@1", provider=None))

        # 20e. P1 #4a, #4b, #4c:
        #   - All 12/12 new capabilities EXPLICITLY declare `gx.method_contract/1` AND pass validation
        #   - Dangling `candidate_newer_version` fails loud in `catalog_invariants.release_catalog_problems`
        #   - Real `JobService.submit` admission rejects over-budget job cleanly with `BudgetExceeded` and 0 started jobs
        install_root = config.HARNESS_ROOT / "plugins" / "installed"
        wp_path = config.CONFIG_DIR / "workflow_packages.json"
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        pins = [catalog.Pin(*r["path"].split("/", 1), r["sha256"]) for r in wp["plugins"]]
        reg = loader.bootstrap(install_root=install_root, catalog_path=wp_path, selected=pins)
        new_exec_11 = [
            "org.gx.macrocycle-target-prep/1.3.0", "org.gx.seq-mpnn/1.3.0",
            "org.gx.macrocycle-rosetta-bridge/1.1.0", "org.gx.biophys-filter/1.4.0",
            "org.gx.model-rfd4/1.4.0", "org.gx.macrocycle-boltzgen/1.3.0",
            "org.gx.model-colabdesign/2.1.0", "org.gx.macrocycle-cofold-eval/1.4.0",
            "org.gx.model-af2-macrocycle/1.1.0", "org.gx.eval-cards.macrocycle/1.7.0",
            "org.gx.eval-cards.macrocycle-rosetta/1.0.0",
        ]
        cap_count = 0
        for rel_p in new_exec_11:
            pid, pver = rel_p.split("/", 1)
            pkg = reg.get(pid, pver)
            for cap_ref in pkg.contributions.capabilities:
                m = shipped._package_bundle(pkg, cap_ref)["manifest"]
                cap_id = f"{m['capability_id']}@{m['version']}"
                self.assertIn("gx.method_contract/1", m.get("applicable_domain") or {}, f"{cap_id} missing explicit gx.method_contract/1")
                has_bind = bool(pkg.contributions.goal_methods.get(cap_id) and pkg.contributions.goal_methods[cap_id].bind)
                self.assertEqual(capability_contract.method_contract_problems(m, has_custom_bind=has_bind), [])
                cap_count += 1
        self.assertEqual(cap_count, 12)

        # Dangling candidate_newer_version in version_routing.json fails catalog_invariants loud!
        with tempfile.TemporaryDirectory() as cfg_td:
            cfg_p = Path(cfg_td)
            for fname in ("workflow_packages.json", "version_routing.json", "science_site_access.json"):
                (cfg_p / fname).write_text((config.CONFIG_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
            vr_bad = json.loads((cfg_p / "version_routing.json").read_text(encoding="utf-8"))
            vr_bad["families"]["signal"] = {"candidate_newer_version": "signal@9", "compatibility_confirmed": False}
            (cfg_p / "version_routing.json").write_text(json.dumps(vr_bad, indent=2), encoding="utf-8")
            dangling_probs = catalog_invariants.release_catalog_problems(config_dir=cfg_p, install_root=install_root)
            self.assertTrue(
                any("signal@9" in p and "candidate_newer_version" in p for p in dangling_probs),
                f"Expected dangling candidate_newer_version error, got {dangling_probs}",
            )
            # Codex G-280 P1 #3: archived candidate_newer_version WITHOUT verified_versions chain MUST fail loud,
            # while active candidate_newer_version without chain succeeds!
            vr_arch = json.loads((config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))
            vr_arch["families"]["yeast-enzyme-mcp"] = {
                "candidate_newer_version": "yeast-enzyme-mcp@2",  # archived only!
                "compatibility_confirmed": True,
            }
            (cfg_p / "version_routing.json").write_text(json.dumps(vr_arch, indent=2), encoding="utf-8")
            arch_probs = catalog_invariants.release_catalog_problems(config_dir=cfg_p, install_root=install_root)
            self.assertTrue(
                any("yeast-enzyme-mcp@2" in p and "candidate_newer_version" in p for p in arch_probs),
                f"Expected archived unchained candidate_newer_version error, got {arch_probs}",
            )
            vr_act = json.loads((config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))
            vr_act["families"]["yeast-enzyme-mcp"] = {
                "candidate_newer_version": "yeast-enzyme-mcp@3",  # active!
                "compatibility_confirmed": True,
            }
            (cfg_p / "version_routing.json").write_text(json.dumps(vr_act, indent=2), encoding="utf-8")
            act_probs = catalog_invariants.release_catalog_problems(config_dir=cfg_p, install_root=install_root)
            self.assertFalse(
                any("yeast-enzyme-mcp@3" in p and "candidate_newer_version" in p for p in act_probs),
                f"Active unchained candidate_newer_version should be accepted, got {act_probs}",
            )

        # Real JobService.submit admission rejects over-budget job cleanly with BudgetExceeded & 0 started jobs!
        study_b = _open_wave25_study(self, extra_spec={"capability_collections": ["public_sources"]})
        conn_b, rid_b = study_b.conn, study_b.run_id
        b_row = conn_b.execute("SELECT budget_ref, limits_json FROM budgets WHERE run_id=? LIMIT 1", (rid_b,)).fetchone()
        self.assertIsNotNone(b_row)
        # Prohibit cpu_seconds (limit=0) on this run's budget and register a neutral compute capability
        lim = json.loads(b_row["limits_json"] or "{}")
        lim["cpu_seconds"] = 0
        conn_b.execute("UPDATE budgets SET limits_json=? WHERE budget_ref=?", (json.dumps(lim), b_row["budget_ref"]))
        conn_b.commit()
        from gx_core.capabilities import environments
        environments.register(conn_b, {
            "env_id": "neutral-budget-env", "kind": "SYSTEM_BINARY",
            "python_executable": sys.executable, "requirements": {},
        }, actor="test_20")
        from gx_core.p0.driver import context as driver_context
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src_probe = config.HARNESS_ROOT / "gx_core" / "__init__.py"
        budget_bundle = {
            "manifest": {
                "capability_id": "neutral-budget-op",
                "version": "1",
                "kind": "SCIENTIFIC_TOOL",
                "env_id": "neutral-budget-env",
                "entry": {"argv_template": ["{env.python}", "-c", "print('ok')"]},
                "parameter_defaults": {},
                "resources": {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 1024},
                "outputs": [{"name": "out.json", "kind": "file:json_report", "required": True}],
                "method_card": {
                    "family": "neutral", "objective": "test", "mechanism": "test", "estimator": "test",
                    "training_data_lineage": "none",
                    "applicable_domain": {"default": {"accepts": "none", "randomness": {"mode": "deterministic"}}},
                },
                "source": {"path": "{harness}/gx_core/__init__.py", "sha256": hashlib.sha256(src_probe.read_bytes()).hexdigest()},
                "licence": "GX test",
                "licence_basis": "GX test",
                "limitations": "test",
                "weights": [],
                "required_data": [],
                "applicable_domain": {"gx.method_contract/1": {}},
            }
        }
        from gx_core.capabilities import shipped
        from gx_core.domain import ids as domain_ids
        from gx_core.persistence import store
        registry.register_candidate(driver_context(conn_b), budget_bundle)
        with store.transaction(conn_b, transaction_owner="test_20", operation="activate_budget_op", run_id=rid_b):
            conn_b.execute(
                "UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id='neutral-budget-op' AND version='1'"
            )
            view_b = registry.candidate(conn_b, "neutral-budget-op@1")
            dig_b = shipped.portable_digest(view_b["bundle"])
            arow_b = registry.asset_row(conn_b, "neutral-budget-op", "1")
            caps_b = json.loads(conn_b.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid_b,)).fetchone()[0])
            caps_b["neutral-budget-op@1"] = dig_b
            conn_b.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (domain_ids.canonical_json(caps_b), rid_b))
            rinp_b = json.loads(conn_b.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_b,)).fetchone()[0])
            rinp_b.setdefault("inputs", {}).setdefault("pi_method_groups", {}).setdefault("*", []).append("neutral-budget-op@1")
            grant_b = {
                "capability_version": "neutral-budget-op@1", "capability_id": "neutral-budget-op", "version": "1",
                "portable_sha256": dig_b, "manifest_sha256": arow_b["content_sha256"],
                "content_artifact_ref": arow_b["content_artifact_ref"],
            }
            rinp_b["inputs"].setdefault("capability_catalog", []).append(grant_b)
            if isinstance(rinp_b["inputs"].get("capabilities"), list):
                rinp_b["inputs"]["capabilities"].append("neutral-budget-op@1")
            pb_b = rinp_b.get("plugin_binding") or rinp_b["inputs"].get("plugin_binding")
            if isinstance(pb_b, dict) and isinstance(pb_b.get("capabilities"), list):
                pb_b["capabilities"].append({
                    k: grant_b[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")
                })
            conn_b.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (domain_ids.canonical_json(rinp_b), rid_b))
        arts_b = ArtifactService(conn_b)
        man_b = arts_b.make_input_manifest(namespace=f"{rid_b}/in", run_id=rid_b, entries=[])
        jobs_before = conn_b.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid_b,)).fetchone()[0]
        svc = JobService(conn_b, actor="test_20")
        with self.assertRaises(BudgetExceeded):
            svc.submit(
                run_id=rid_b,
                capability_version="neutral-budget-op@1",
                input_manifest_ref=man_b.artifact_ref,
                idempotency_key="idem_overbudget_admission",
                parameters={},
                purpose="workflow_step",
            )
        jobs_after = conn_b.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid_b,)).fetchone()[0]
        self.assertEqual(jobs_after, jobs_before)

        # 20f. Claude G-279 P1-1 & P1-2:
        #   - Catalog-derived `release_catalog_report()` (no manual tuples!) passes with 0 problems
        #     and automatically covers strict taxonomy packages + multi-version knowledge playbooks.
        #   - Host-side Runner._observe_runtime_dependencies observes requirements (`dists`), python,
        #     prefix, AND optional `gx-runtime-observation.json`, and `runtime_dependency_conflict()`
        #     detects requirement drift, python drift, worker_observation contradiction, and
        #     `mutated_during_execution`.
        rep = catalog_invariants.release_catalog_report()
        self.assertTrue(rep["ok"], f"Catalog-derived verify-catalog failed: {rep['problems']}")
        self.assertEqual(rep["problems"], [])
        self.assertIn("macrocycle-design-playbook@2.3.0", rep["checked"]["checked_knowledge_skills"])
        self.assertIn("org.gx.model-af2-macrocycle/1.1.0", rep["checked"]["strict_taxonomy_packages"])

        from gx_core.capabilities import pkg_digest
        from gx_core.jobs.runner import Runner
        obs = Runner._observe_runtime_dependencies({
            "python_executable": sys.executable,
            "digest_module": str(Path(pkg_digest.__file__).resolve()),
            "packages": [],
            "requirements": ["jsonschema"],
        })
        self.assertNotIn("unobserved_reason", obs)
        self.assertTrue(obs.get("python"))
        self.assertIn("jsonschema", obs.get("dists", {}))
        self.assertIsNotNone(obs["dists"]["jsonschema"])
        # Matching admission -> None conflict
        adm_req = {
            "method_dependencies": {
                "python": obs["python"],
                "python_pkg:jsonschema": obs["dists"]["jsonschema"],
            }
        }
        self.assertIsNone(pkg_digest.runtime_dependency_conflict(adm_req, {"runtime_dependencies": {"at_launch": obs, "at_finish": obs}}))
        # Drifted requirement version -> explicit conflict
        drifted_obs = {**obs, "dists": {"jsonschema": "0.0.0-drifted"}}
        conf_req = pkg_digest.runtime_dependency_conflict(adm_req, {"runtime_dependencies": {"at_launch": obs, "at_finish": drifted_obs}})
        self.assertIsNotNone(conf_req)
        self.assertTrue(any(m.get("key") == "python_pkg:jsonschema" for m in conf_req["mismatches"]))
        # Worker self-observation (`gx-runtime-observation.json`) ingested & compared against admission
        obs_dir = work / "worker_obs_out"
        obs_dir.mkdir(parents=True, exist_ok=True)
        (obs_dir / "gx-runtime-observation.json").write_text(
            json.dumps({"python": "3.99.0-mismatch", "dists": {"jsonschema": obs["dists"]["jsonschema"]}}),
            encoding="utf-8",
        )
        w_obs = Runner._read_worker_runtime_observation(str(obs_dir))
        self.assertEqual(w_obs["python"], "3.99.0-mismatch")
        conf_worker = pkg_digest.runtime_dependency_conflict(
            adm_req, {"runtime_dependencies": {"at_launch": obs, "worker_observation": w_obs}}
        )
        self.assertIsNotNone(conf_worker)
        self.assertTrue(any(m.get("phase") == "worker_observation" and m.get("key") == "python" for m in conf_worker["mismatches"]))
        # Mid-execution mutation flag always produces explicit conflict
        conf_mut = pkg_digest.runtime_dependency_conflict(
            adm_req, {"runtime_dependencies": {"at_launch": obs, "at_finish": obs, "mutated_during_execution": True}}
        )
        self.assertIsNotNone(conf_mut)
        self.assertTrue(conf_mut.get("mutated_during_execution"))

        # 20g (Codex G-282 §2): End-to-end signed manifest declaring ONLY `requirements` (no content_digest_packages,
        # no callback, no `python` key) -> v6_method_context.dependencies() emits `python_pkg:jsonschema`,
        # real JobService.submit() auto-writes `runtime_dependency_probe.requirements == ["jsonschema"]`,
        # Runner observes matching version (0 conflict), and identical drifted version at launch & finish blocks reuse!
        import importlib.metadata as _imeta
        js_ver = _imeta.version("jsonschema")
        req_only_manifest = {
            "capability_id": "neutral-req-only",
            "version": "1",
            "kind": "SCIENTIFIC_TOOL",
            "env_id": "neutral-budget-env",
            "entry": {"argv_template": ["{env.python}", "-c", "import json, pathlib, sys; (pathlib.Path(sys.argv[1]) / 'out.json').write_text(json.dumps(dict(ok=True)))", "{out.dir}"]},
            "parameter_defaults": {},
            "resources": {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 512},
            "outputs": [{"name": "out.json", "kind": "file:json_report", "required": True}],
            "method_card": {
                "family": "neutral", "objective": "test", "mechanism": "test", "estimator": "test",
                "training_data_lineage": "none",
                "applicable_domain": {"default": {"accepts": "none", "randomness": {"mode": "deterministic"}}},
            },
            "source": {"path": "{harness}/gx_core/__init__.py", "sha256": hashlib.sha256(src_probe.read_bytes()).hexdigest()},
            "licence": "GX test",
            "licence_basis": "GX test",
            "limitations": "test",
            "weights": [],
            "required_data": [],
            "applicable_domain": {
                "gx.method_contract/1": {
                    "runtime_dependencies": {"requirements": {"jsonschema": f"=={js_ver}"}},
                }
            },
        }
        with mock.patch.object(v6_method_context.goal, "method", return_value=None):
            deps_ro = v6_method_context.dependencies(None, "r", "neutral-req-only@1", sys.executable, manifest=req_only_manifest)
        self.assertEqual(deps_ro, {"python_pkg:jsonschema": js_ver})
        # Arbitrary callback key stays outside python_pkg:* namespace
        with mock.patch.object(v6_method_context.goal, "method", return_value=SimpleNamespace(dependencies=lambda cap, exe, probe: {"extra_fact": "v1"})):
            deps_ro_cb = v6_method_context.dependencies(None, "r", "neutral-req-only@1", sys.executable, manifest=req_only_manifest)
        self.assertEqual(deps_ro_cb, {"python_pkg:jsonschema": js_ver, "extra_fact": "v1"})

        # Submit real job with requirements-only manifest on a standard run (no Goal-node fence)
        from gx_core import budgets as budgets_mod
        from gx_core.persistence import records as rec_mod
        b_ro_ref = budgets_mod.create_root(conn_b, run_id=None, actor="test_20", profile_name="p0")
        with store.transaction(conn_b, transaction_owner="test_20", operation="create_req_only_run"):
            rid_ro = rec_mod.create_run(
                conn_b,
                objective="codex g282 requirements-only probe check",
                project_ref="g282-req-only",
                actor="test_20",
                budget_ref=b_ro_ref,
                inputs={},
            )
            for st_name in ("AUDITING", "PLANNING", "ACTIVE"):
                store.transition(conn_b, machine="run", subject_id=rid_ro, to_state=st_name, actor="test_20")
        registry.register_candidate(driver_context(conn_b), {"manifest": req_only_manifest})
        with store.transaction(conn_b, transaction_owner="test_20", operation="activate_req_only", run_id=rid_ro):
            conn_b.execute("UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id='neutral-req-only' AND version='1'")
        man_ro_in = arts_b.make_input_manifest(namespace=f"{rid_ro}/in", run_id=rid_ro, entries=[])
        with mock.patch.object(v6_method_context.goal, "method", return_value=SimpleNamespace(dependencies=lambda cap, exe, probe: {"extra_fact": "v1"})):
            sub_ro = svc.submit(
                run_id=rid_ro,
                capability_version="neutral-req-only@1",
                input_manifest_ref=man_ro_in.artifact_ref,
                idempotency_key="idem_req_only_probe",
                parameters={},
                purpose="workflow_step",
            )
        job_ro_id = sub_ro["job_id"]
        done_ro = svc.wait(job_ro_id)
        while not done_ro["terminal"]:
            done_ro = svc.wait(job_ro_id)
        self.assertEqual(done_ro["status"], "SUCCEEDED", done_ro)
        # Inspect real written job spec -> runtime_dependency_probe has ONLY ["jsonschema"] (never "extra_fact")!
        from gx_core.jobs import executor as job_executor
        spec_written = json.loads(job_executor.paths(store.data_root(conn_b) / "jobs", job_ro_id).spec.read_text(encoding="utf-8"))
        self.assertIn("runtime_dependency_probe", spec_written)
        self.assertEqual(spec_written["runtime_dependency_probe"]["requirements"], ["jsonschema"])
        self.assertEqual(spec_written["runtime_dependency_probe"]["packages"], [])
        # Inspect persisted admission + completion manifests from real Job run!
        from gx_core.p0 import manifest as p0_manifest
        man_ro = p0_manifest.read_manifest(conn_b, job_ro_id)
        self.assertEqual(man_ro["admission"]["method_dependencies"], {"python_pkg:jsonschema": js_ver, "extra_fact": "v1"})
        rt_ro = man_ro["completion"]["runtime_dependencies"]
        self.assertEqual(rt_ro["at_launch"]["dists"].get("jsonschema"), js_ver)
        self.assertEqual(rt_ro["at_finish"]["dists"].get("jsonschema"), js_ver)
        # Matching version -> None conflict
        self.assertIsNone(pkg_digest.runtime_dependency_conflict(man_ro["admission"], man_ro["completion"]))
        # Identical drifted version at BOTH at_launch and at_finish -> explicit conflict (2 mismatches, blocks reuse)!
        drifted_ro = {**rt_ro["at_launch"], "dists": {"jsonschema": "0.1"}}
        conf_both_drifted = pkg_digest.runtime_dependency_conflict(
            man_ro["admission"], {"runtime_dependencies": {"at_launch": drifted_ro, "at_finish": drifted_ro}}
        )
        self.assertIsNotNone(conf_both_drifted)
        self.assertEqual(len(conf_both_drifted["mismatches"]), 2)
        self.assertEqual({m["phase"] for m in conf_both_drifted["mismatches"]}, {"at_launch", "at_finish"})

    def test_21_phase5d_field_bug_regressions(self) -> None:
        """Targeted regressions for the 3 Phase 5D field defects (zero gx_core edits)."""
        import jsonschema as _js
        from gx_core.p0 import sci_verification

        sci_schema_bytes = SCI_SCHEMA_PATH.read_bytes()
        sci_schema_sha = hashlib.sha256(sci_schema_bytes).hexdigest()
        sci_validator = _js.Draft202012Validator(json.loads(sci_schema_bytes.decode("utf-8")))

        with tempfile.TemporaryDirectory(prefix="gx-p5d-reg-") as td:
            td_path = Path(td)

            # 1. target_prep_v6 constant-offset TargetSpec passes Draft 2020-12 & sci_verification VERIFIED/ELIGIBLE
            pdb_path = td_path / "rec.pdb"
            pdb_path.write_text(
                "ATOM      1  N   ALA A  25       0.000   0.000   0.000  1.00 20.00           N\n"
                "ATOM      2  CA  ALA A  25       1.450   0.000   0.000  1.00 20.00           C\n"
                "ATOM      3  C   ALA A  25       2.000   1.420   0.000  1.00 20.00           C\n"
                "ATOM      4  O   ALA A  25       1.250   2.390   0.000  1.00 20.00           O\n"
                "ATOM      5  CB  ALA A  25       1.960  -0.760  -1.220  1.00 20.00           C\n"
                "ATOM      6  N   GLY A  26       3.320   1.550   0.000  1.00 20.00           N\n"
                "ATOM      7  CA  GLY A  26       3.950   2.860   0.000  1.00 20.00           C\n"
                "ATOM      8  C   GLY A  26       5.460   2.780   0.000  1.00 20.00           C\n"
                "ATOM      9  O   GLY A  26       6.050   1.700   0.000  1.00 20.00           O\n"
                "END\n",
                encoding="utf-8",
            )
            tp_out = td_path / "tp_out"
            tp_script = HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-target-prep/1.3.0/job-scripts/target_prep_v6.py"
            res_tp = subprocess.run(
                [sys.executable, "-I", "-B", str(tp_script),
                 "--structure", str(pdb_path), "--target-id", "MDM2_TEST", "--target-chains", "A",
                 "--chemistry", "head_to_tail_amide", "--length-min", "8", "--length-max", "14",
                 "--out", str(tp_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_tp.returncode, 0, res_tp.stderr)
            ts_doc = json.loads((tp_out / "target-spec.json").read_text(encoding="utf-8"))
            self.assertEqual(list(sci_validator.iter_errors(ts_doc)), [])
            self.assertEqual(ts_doc["numbering"][0]["from_scheme"], "label")
            self.assertEqual(ts_doc["numbering"][0]["to_scheme"], "author")
            self.assertEqual(ts_doc["numbering"][0]["offset"], 24)
            staged_tp = {f.name: (f, _sha256_file(f)) for f in tp_out.iterdir() if f.is_file()}
            staged_docs_tp = {f.name: json.loads(f.read_text(encoding="utf-8")) for f in tp_out.iterdir() if f.suffix == ".json"}
            rcpt_tp = sci_verification.verify_staged_job_outputs(
                conn=None, run_id="gxr_p5d_reg", job_id="gxj_p5d_tp",
                capability="macrocycle-target-prep@6", admission={},
                staged_files=staged_tp, staged_docs=staged_docs_tp,
            )
            self.assertEqual(rcpt_tp["overall_scientific_verdict"], "VERIFIED")
            self.assertTrue(rcpt_tp["schema_validation"]["valid"])
            self.assertTrue(all(r["eligibility_status"] == "ELIGIBLE" for r in rcpt_tp["consumption_eligibility"]))

            # 2. bio-verifier/2.0.0 emits original_covalent_connectivity iff matching _struct_conn exists
            cif_no_conn = td_path / "cyc_noconn.cif"
            _write_minimal_cyclic_cif(cif_no_conn, models=[(1, 1.33)])
            cif_with_conn = td_path / "cyc_conn.cif"
            cif_with_conn.write_text(
                cif_no_conn.read_text(encoding="utf-8")
                + "\nloop_\n"
                "_struct_conn.id\n_struct_conn.conn_type_id\n"
                "_struct_conn.ptnr1_label_asym_id\n_struct_conn.ptnr1_label_comp_id\n"
                "_struct_conn.ptnr1_label_seq_id\n_struct_conn.ptnr1_label_atom_id\n"
                "_struct_conn.ptnr1_auth_asym_id\n_struct_conn.ptnr1_auth_seq_id\n"
                "_struct_conn.ptnr2_label_asym_id\n_struct_conn.ptnr2_label_comp_id\n"
                "_struct_conn.ptnr2_label_seq_id\n_struct_conn.ptnr2_label_atom_id\n"
                "_struct_conn.ptnr2_auth_asym_id\n_struct_conn.ptnr2_auth_seq_id\n"
                "covale1 covale A GLY 4 C A 4 A GLY 1 N A 1\n",
                encoding="utf-8",
            )
            cif_derived_conn = td_path / "cyc_derived_conn.cif"
            cif_derived_conn.write_text(
                cif_with_conn.read_text(encoding="utf-8").replace("covale1 covale", "covale_gx1 covale"),
                encoding="utf-8",
            )
            for label, cif_p, expect_raw_conn in (
                ("with_conn", cif_with_conn, True),
                ("derived_gx_conn", cif_derived_conn, False),
                ("no_conn", cif_no_conn, False),
            ):
                csha = _sha256_file(cif_p)
                coh_p = td_path / f"cohort_{label}.json"
                coh_doc = _build_valid_cohort_v4(
                    job_id=f"gxj_{label}",
                    capability="macrocycle-stage1-filter@9",
                    cif_path=cif_p,
                    cif_rel=cif_p.name,
                    member_id="cand-0",
                    sequence="GGGG",
                    polymer_type="peptide_l",
                    binder_chain="A",
                )
                coh_p.write_text(json.dumps(coh_doc), encoding="utf-8")
                payload = {
                    "verifier_mode": "v2",
                    "verifier_id": "org.gx.bio.structure_verifier/2",
                    "operator_version": "org.gx.bio-verifier/2.0.0",
                    "job_id": f"gxj_{label}",
                    "run_id": "gxr_p5d_reg",
                    "capability": "macrocycle-stage1-filter@9",
                    "staged_files": {
                        cif_p.name: [str(cif_p), csha],
                        "candidate-cohort.json": [str(coh_p), _sha256_file(coh_p)],
                    },
                    "target_spec": {"entities": [], "design_constraints": {"chemistry": "head_to_tail_amide"}},
                    "evaluation_criteria": None,
                    "criteria_sha256": "",
                    "reference_structure_path": None,
                    "contract_schemas": {"science_io": {"path": str(SCI_SCHEMA_PATH), "sha256": sci_schema_sha}},
                    "pkg_digest_helper": None,
                }
                res_v = subprocess.run(
                    [sys.executable, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
                    input=json.dumps(payload), capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_v.returncode, 0, res_v.stderr)
                rcpt_v = json.loads(res_v.stdout)
                row_v = rcpt_v["consumption_eligibility"][0]
                self.assertEqual(row_v["eligibility_status"], "ELIGIBLE")
                self.assertIn("covalent_closure", row_v["verified_dimensions"])
                if expect_raw_conn:
                    self.assertIn("original_covalent_connectivity", row_v["verified_dimensions"])
                    proj = consumption_gate._raw_connectivity_projection(None, "gxr_p5d_reg", {
                        "downstream_purpose": "general_downstream",
                        "eligibility_status": row_v["eligibility_status"],
                        "verified_dimensions_json": json.dumps(row_v["verified_dimensions"]),
                    })
                    self.assertEqual(proj["eligibility_status"], "ELIGIBLE")
                else:
                    self.assertNotIn("original_covalent_connectivity", row_v["verified_dimensions"])

            # 3. eval_macrocycle_interface_developability_v7 resolves FoldTree jump without calling get_jump_id_from_chain
            ros_src = (
                HARNESS_ROOT / "plugins/installed/org.gx.eval-cards.macrocycle-rosetta/1.0.0"
                / "job-scripts/eval_macrocycle_interface_developability_v7.py"
            ).read_text(encoding="utf-8")
            self.assertNotIn("get_jump_id_from_chain(", ros_src)
            self.assertIn("downstream_jump_residue", ros_src)


if __name__ == "__main__":
    unittest.main()
