"""Step 11 (Post-Stage 2C) Real-Science Autonomy, Fix A (archival-molecule-qc@1.1.0),
Fix B (record-method-builder@1.1.0 spec-as-data), and Pre-Frozen Budget/Invariant Gates.
"""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import hashlib
from io import StringIO
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GX_H_ROOT = _REPO_ROOT / "gx-h"
for _p in (str(_REPO_ROOT), str(_GX_H_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from acceptance.v62a import interleavings_fixture as fx
from acceptance.v622.test_close import CloseStudy
from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as cap_contract, shipped
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    cli,
    harness_policy,
    recipe_archive,
    schema as p0_schema,
    v621_policy,
    v62_outputs,
    v6_goal,
    v6_jobs,
)
from gx_core.p0.operator import local_context
from gx_core.persistence import store
from gx_core.plugins import catalog_invariants, development, goal, loader
from gx_core.plugins.catalog import Catalog

REPO = Path(__file__).resolve().parents[2]
GX_H = REPO / "gx-h"
EXAMPLE_RECORD = REPO / "examples" / "record-method-authoring"

STEP11_BASE_COMMIT = "afd922dd7b0fe0161256a8d99be416d5f131c5f6"
STEP11_FINAL_COMMIT = "a0a7f853b199382ce155f827d01dc5f4bf689fb5"
STEP11_GX_CORE_NET_BUDGET = 60
EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"

ZERO_DIFF_PATHS = (
    "gx-h/contracts",
    "gx-h/gx_core/persistence",
    "gx-h/gx_core/plugins/loader.py",
    "gx-h/gx_core/plugins/catalog.py",
    "gx-h/gx_core/p0/v6_method_context.py",
    "gx-h/plugins/installed/org.gx.archival-molecule-qc/1.0.0",
    "gx-h/plugins/installed/org.gx.record-method-builder/1.0.0",
)

TREHALOSE_PARAMS = {
    "source_quote": "an asynchronous job API service to map the identifiers of one database to another",
    "cohort_rows": "candidates",
    "cohort_id": "accession",
    "evidence_rows": "pointers",
    "evidence_id": "entry",
    "evidence_value": "pmid",
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _installed_plugins_snapshot() -> dict[str, str]:
    """Hash EVERY file under plugins/installed/ plus workflow_packages.json & static_catalog_index.json."""
    snap: dict[str, str] = {}
    root = config.HARNESS_ROOT / "plugins" / "installed"
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[str(p.relative_to(config.HARNESS_ROOT))] = _sha256_file(p)
    for rel in ("config/workflow_packages.json", "config/static_catalog_index.json"):
        snap[rel] = _sha256_file(config.HARNESS_ROOT / rel)
    return snap


def _make_preretirement_config_copy(dst_dir: Path) -> Path:
    """Create a temporary pre-retirement copy of gx-h/config where @1.0.0 Fab & Builder were still active."""
    import shutil

    shutil.copytree(config.CONFIG_DIR, dst_dir)
    # Remove static_catalog_index.json so discovery reads the temporary workflow_packages.json directly
    idx = dst_dir / "static_catalog_index.json"
    if idx.exists():
        idx.unlink()
    wp_path = dst_dir / "workflow_packages.json"
    wp = json.loads(wp_path.read_text(encoding="utf-8"))
    # Re-activate archival-fab-coverage@1 on org.gx.archival-molecule-qc/1.0.0
    am = wp.get("archived_methods") or {}
    am.pop("org.gx.archival-molecule-qc/1.0.0", None)
    wp["archived_methods"] = am
    # Move org.gx.record-method-builder/1.0.0 back into active plugins (temporarily removing 1.1.0 to simulate pre-Step11)
    ap = wp.get("archived_plugins") or []
    bld100 = next(r for r in ap if r.get("path") == "org.gx.record-method-builder/1.0.0")
    wp["archived_plugins"] = [r for r in ap if r.get("path") != "org.gx.record-method-builder/1.0.0"]
    wp["plugins"] = [
        r for r in wp["plugins"] if r.get("path") not in ("org.gx.archival-molecule-qc/1.1.0", "org.gx.record-method-builder/1.1.0")
    ] + [bld100]
    wp_path.write_text(json.dumps(wp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dst_dir


def _write_fab_fixtures(directory: Path) -> tuple[Path, Path]:
    """Build minimal valid wwPDB-style Fab mmCIF + IMGT numbering fixture for archival-fab-coverage@2."""
    vh_seq = "A" * 120
    vl_seq = "G" * 110
    atom_lines = []
    aid = 1
    for ch, ent, nres in (("H", "1", len(vh_seq)), ("L", "2", len(vl_seq))):
        for seq_i in range(1, nres + 1):
            # Omit 2 CDR3 residues on VH (110, 111) so matched_positions < mapped_positions cleanly
            if ch == "H" and seq_i in (110, 111):
                continue
            x = float(seq_i) * 3.8
            y = 0.0 if ch == "H" else 12.0
            atom_lines.append(
                f"ATOM {aid} C CA . ALA {ch} {ent} {seq_i} ? {x:.3f} {y:.3f} 0.000 1.00 20.00 1"
            )
            aid += 1
    cif_text = "\n".join(
        [
            "data_9FAB",
            "_entry.id 9FAB",
            "loop_",
            "_entity.id",
            "_entity.pdbx_description",
            "1 'FAB HEAVY CHAIN'",
            "2 'FAB LIGHT CHAIN'",
            "loop_",
            "_entity_poly.entity_id",
            "_entity_poly.type",
            "_entity_poly.pdbx_seq_one_letter_code_can",
            f"1 polypeptide(L) {vh_seq}",
            f"2 polypeptide(L) {vl_seq}",
            "loop_",
            "_struct_asym.id",
            "_struct_asym.entity_id",
            "H 1",
            "L 2",
            "loop_",
            "_pdbx_struct_oper_list.id",
            "_pdbx_struct_oper_list.type",
            "1 'identity operation'",
            "loop_",
            "_pdbx_struct_assembly_gen.assembly_id",
            "_pdbx_struct_assembly_gen.oper_expression",
            "_pdbx_struct_assembly_gen.asym_id_list",
            "1 1 H,L",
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
            "_atom_site.pdbx_PDB_ins_code",
            "_atom_site.Cartn_x",
            "_atom_site.Cartn_y",
            "_atom_site.Cartn_z",
            "_atom_site.occupancy",
            "_atom_site.B_iso_or_equiv",
            "_atom_site.pdbx_PDB_model_num",
            *atom_lines,
            "#",
        ]
    )
    cif_path = directory / "9FAB.cif"
    cif_bytes = (cif_text + "\n").encode("utf-8")
    cif_path.write_bytes(cif_bytes)

    num_doc = {
        "schema": "gx.archival-fab-numbering/1",
        "scheme": "IMGT",
        "entry": "9FAB",
        "assembly_id": "1",
        "algorithm": "anarci-synthetic",
        "version": "1.0",
        "source_mmcif_sha256": hashlib.sha256(cif_bytes).hexdigest(),
        "chains": {
            "VH": {
                "label_asym_id": "H",
                "entity_id": "1",
                "chain_type": "H",
                "polymer_sha256": hashlib.sha256(vh_seq.encode()).hexdigest(),
                "first_label_seq_id": 1,
                "last_label_seq_id": len(vh_seq),
                "positions": [[i, ""] for i in range(1, len(vh_seq) + 1)],
            },
            "VL": {
                "label_asym_id": "L",
                "entity_id": "2",
                "chain_type": "K",
                "polymer_sha256": hashlib.sha256(vl_seq.encode()).hexdigest(),
                "first_label_seq_id": 1,
                "last_label_seq_id": len(vl_seq),
                "positions": [[i, ""] for i in range(1, len(vl_seq) + 1)],
            },
        },
    }
    num_path = directory / "9FAB_imgt.json"
    num_path.write_text(json.dumps(num_doc, indent=2) + "\n", encoding="utf-8")
    return cif_path, num_path


def _start_research_run(
    state: Path,
    run_key: str,
    goal_text: str,
    *,
    capabilities: list[str],
    input_files: list[dict],
    project: str = "step11-test",
    objective_scope: str = "run",
    extra_cfg: dict | None = None,
) -> str:
    run_budget = {
        "job_submissions": 30,
        "api_calls": 40,
        "tokens": 200000,
        "cpu_seconds": 1200,
        "worker_tasks": 40,
        "gpu_jobs": 0,
        "gpu_minutes": 0,
        "wall_hours": 1,
    }
    workspace_budget = {k: (v * 4 if v else 0) for k, v in run_budget.items()}
    cfg = {
        "project": project,
        "research_effort": "medium",
        "capabilities": capabilities,
        "input_files": input_files,
        "workspace": {"objective_scope": objective_scope},
        "workspace_budget": workspace_budget,
        "run_budget": run_budget,
        **(extra_cfg or {}),
    }
    cfg_path = state.parent / f"cfg_{run_key}.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    state.mkdir(parents=True, exist_ok=True)
    args = SimpleNamespace(
        command="research",
        goal=goal_text,
        goal_file=None,
        task_card=None,
        goal_config=cfg_path,
        research_effort=None,
        input=None,
        capability=None,
    )
    from gx_core.native_release import native_state
    from gx_core.p0 import cli as p0_cli

    spec = p0_cli.start_specification(args)
    with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
        p0_schema.install(conn)
        res = p0_cli.start(conn, state, spec, run_key=run_key)
    return res["run_id"]


class _TargetedCloseStudy(CloseStudy):
    """CloseStudy subclass targeting an exact `run_id` inside a multi-run state DB."""

    def __init__(self, directory: Path, target_run_id: str):
        super().__init__(directory, reopen=True)
        self._target_run_id = target_run_id

    def __enter__(self):
        from unittest.mock import patch
        from gx_core.native_release import native_state
        from gx_core.p0.roots import Roots

        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.stack.enter_context(native_state(self.state))
            self.conn = self.stack.enter_context(closing(store.open_store(self.state / "gx.db")))
            self.run_id = self._target_run_id
            info = self.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
            self.materials = [f["artifact_ref"] for f in json.loads(info[0])["files"]]
            self.stack.enter_context(patch("gx_core.p0.roots.tempfile.gettempdir", return_value=str(self.directory)))
            self.roots = Roots(self.conn, run_id=self.run_id, cwd=self.state, token_budget=10)
            self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
            return self
        except BaseException:
            self.stack.close()
            raise


def _reopen_run(state_parent: Path, run_id: str) -> CloseStudy:
    """Open CloseStudy against a state DB that may hold multiple independent runs, targeting exact `run_id`."""
    return _TargetedCloseStudy(state_parent, run_id)


class TestStep11BudgetAndReleaseInvariants(unittest.TestCase):
    """Machine-gated Step 11 complexity budget, Fix A, Fix B, cold-restore, and cross-DB recipe tests."""

    def test_01_step11_gx_core_budget_and_frozen_invariants(self):
        """Enforce historical Step 11 afd922dd..a0a7f853 gx_core net <= +60 plus live frozen paths, 0 .pyc & legacy defaults."""
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")
        self.assertEqual(list((GX_H / "plugins").rglob("*.pyc")), [])

        for rel in ZERO_DIFF_PATHS:
            res = subprocess.run(
                ["git", "diff", STEP11_BASE_COMMIT, "--", rel],
                cwd=str(REPO),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), "", f"Unexpected diff vs {STEP11_BASE_COMMIT[:8]} in {rel}:\n{res.stdout}")

        numstat = subprocess.run(
            ["git", "diff", "--numstat", f"{STEP11_BASE_COMMIT}..{STEP11_FINAL_COMMIT}", "--", "gx-h/gx_core"],
            cwd=str(REPO),
            text=True,
            capture_output=True,
            check=True,
        )
        added = deleted = 0
        for line in numstat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        net = added - deleted
        self.assertLessEqual(
            net,
            STEP11_GX_CORE_NET_BUDGET,
            f"Step 11 gx_core net growth +{added}/-{deleted} = {net:+d} exceeds budget <= +{STEP11_GX_CORE_NET_BUDGET}",
        )

    def test_02_fix_a_archival_fab_coverage_v2_permutations_distinct_refs_and_cold_restore(self):
        """Fix A: @2 required slots, 2/2 named permutations, same-node distinct outputs, identical ref refusal, CN/EN aliases, & @1/@2 same-DB cold-restore."""
        # 1) Manifest contract check (Claude R03 §5.2: ALL fixed slots required!)
        fab2_man = json.loads(
            (GX_H / "plugins/installed/org.gx.archival-molecule-qc/1.1.0/methods/archival-fab-coverage.json").read_text(encoding="utf-8")
        )["manifest"]
        mc = cap_contract.compile_contract(fab2_man, capability_version="archival-fab-coverage@2")
        self.assertEqual(mc.ordered_fixed_roles, ("structure", "numbering"))
        self.assertFalse(any(not s.required for s in mc.fixed_slots), mc.fixed_slots)

        # 2) Catalog visibility: @1 retired, @2 active with CN/EN aliases, archival-peptide-coverage@1 untouched on @1.0.0
        snap = catalog_index._snapshot(include_archived=False)
        active_by_cap = {m["capability_version"]: m for m in snap.methods}
        self.assertNotIn("archival-fab-coverage@1", active_by_cap)
        self.assertIn("archival-fab-coverage@2", active_by_cap)
        self.assertEqual(active_by_cap["archival-fab-coverage@2"]["provider"], "org.gx.archival-molecule-qc@1.1.0")
        self.assertIn("archival-peptide-coverage@1", active_by_cap)
        self.assertEqual(active_by_cap["archival-peptide-coverage@1"]["provider"], "org.gx.archival-molecule-qc@1.0.0")
        aliases = set(active_by_cap["archival-fab-coverage@2"].get("aliases") or ())
        self.assertTrue({"Fab", "CDR", "抗体", "抗體"} <= aliases, aliases)

        # 3) Real CPU jobs through gx_decide_revision: both named permutations, identical ref refused, missing slot/extra param refused
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cif_path, num_path = _write_fab_fixtures(td_path)
            state = td_path / "ws_fab" / "state"
            rid_fab = _start_research_run(
                state,
                "rk-fab-v2",
                "Evaluate IMGT CDR coverage on 9FAB.",
                capabilities=["archival-fab-coverage@2"],
                input_files=[
                    {"path": str(cif_path), "role": "structure"},
                    {"path": str(num_path), "role": "numbering"},
                ],
            )
            with _reopen_run(state.parent, rid_fab) as s:
                files = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["files"]
                by_role = {f["role"]: f["artifact_ref"] for f in files}
                actor = s.next_actor("run")
                br = fx.branch("fab_checks")
                br["budget_limits"] = {"job_submissions": 6, "cpu_seconds": 120}

                # Permutation A: [structure, numbering] AND Permutation B: [numbering, structure]
                n_a = {
                    "op": "add_node",
                    "node": "local:fab_perm_a",
                    "branch": "local:fab_checks",
                    "capability": "archival-fab-coverage@2",
                    "inputs": [
                        {"role": "structure", "ref": by_role["structure"]},
                        {"role": "numbering", "ref": by_role["numbering"]},
                    ],
                    "parameters": {},
                    "question": "Check Fab CDR coverage (structure, numbering)",
                }
                n_b = {
                    "op": "add_node",
                    "node": "local:fab_perm_b",
                    "branch": "local:fab_checks",
                    "capability": "archival-fab-coverage@2",
                    "inputs": [
                        {"role": "numbering", "ref": by_role["numbering"]},
                        {"role": "structure", "ref": by_role["structure"]},
                    ],
                    "parameters": {},
                    "question": "Check Fab CDR coverage (numbering, structure)",
                    "independent_repeat": True,
                }
                dec = s.call(
                    actor,
                    "gx_decide_revision",
                    {"decision": fx.draft(br, n_a, n_b, evidence=[by_role["structure"], by_role["numbering"]])},
                    "fab-perms",
                )
                j_a = s.settle(dec["aliases"]["local:fab_perm_a"])
                j_b = s.settle(dec["aliases"]["local:fab_perm_b"])
                out_a = ArtifactService(s.conn).read_json(v62_outputs.published_outputs(s.conn, s.run_id, j_a["job_id"])[0]["artifact_ref"])
                out_b = ArtifactService(s.conn).read_json(v62_outputs.published_outputs(s.conn, s.run_id, j_b["job_id"])[0]["artifact_ref"])
                self.assertEqual(out_a["mapped_positions"], 63)
                self.assertEqual(out_a["matched_positions"], 61)
                self.assertEqual(out_a["matched_positions"], out_b["matched_positions"])

                # True SINGLE upstream producer node emitting TWO distinct named outputs (structure.cif & numbering.json)
                # resolved via real v6_jobs._dependencies -> v6_jobs.bind_inputs (Codex R01 §3)!
                from gx_core.domain import ids as gx_ids

                art_svc = ArtifactService(s.conn)
                up_job_id = "gxj_step11_single_up_pair"
                up_node_id = "node_step11_single_up_pair"
                cif_raw = cif_path.read_bytes()
                num_raw = num_path.read_bytes()
                up_cif = art_svc.publish_bytes(
                    namespace=s.run_id,
                    rel_path=f"jobs/{up_job_id}/structure.cif",
                    run_id=s.run_id,
                    job_id=up_job_id,
                    kind="job_output",
                    origin="JOB_OUTPUT",
                    data=cif_raw,
                    media_type="text/plain",
                    provenance={"output_name": "structure.cif", "capability": "synthetic-fab-pair@1"},
                )
                up_num = art_svc.publish_bytes(
                    namespace=s.run_id,
                    rel_path=f"jobs/{up_job_id}/numbering.json",
                    run_id=s.run_id,
                    job_id=up_job_id,
                    kind="job_output",
                    origin="JOB_OUTPUT",
                    data=num_raw,
                    media_type="application/json",
                    provenance={"output_name": "numbering.json", "capability": "synthetic-fab-pair@1"},
                )
                up_runtime = {"env_id": "control-plane-python", "python_version": "3.11", "manifest_sha256": "0" * 64}
                up_identity = {
                    "version": 1,
                    "capability": "synthetic-fab-pair@1",
                    "manifest_sha256": "1" * 64,
                    "roles": [],
                    "parameters": {},
                    "runtime": up_runtime,
                    "module_provider": None,
                }
                up_exec_key = gx_ids.sha256_of_obj(up_identity)
                adm_doc = {
                    "job_id": up_job_id,
                    "run_id": s.run_id,
                    "owner": {"kind": "graph_node", "node_id": up_node_id, "exec_key": up_exec_key},
                    "capability": {"id": "synthetic-fab-pair", "version": "1", "sha256": "1" * 64},
                    "inputs": [],
                    "input_manifest": {"sha256": "0" * 64},
                    "parameters": {},
                    "runtime": up_runtime,
                    "declared_outputs": [
                        {"name": "structure.cif", "kind": "file:text", "required": True},
                        {"name": "numbering.json", "kind": "file:json", "required": True},
                    ],
                }
                adm_sha = gx_ids.sha256_of_obj(adm_doc)
                comp_doc = {
                    "schema": "gx.execution.completion/1",
                    "job_id": up_job_id,
                    "admission_sha256": adm_sha,
                    "status": "SUCCEEDED",
                    "logs": [],
                    "outputs": [
                        {"output_name": "structure.cif", "artifact_ref": up_cif.artifact_ref, "sha256": up_cif.sha256, "runner_sha256": up_cif.sha256, "bytes": len(cif_raw), "kind": "job_output"},
                        {"output_name": "numbering.json", "artifact_ref": up_num.artifact_ref, "sha256": up_num.sha256, "runner_sha256": up_num.sha256, "bytes": len(num_raw), "kind": "job_output"},
                    ],
                }
                comp_sha = gx_ids.sha256_of_obj(comp_doc)
                s.conn.execute("PRAGMA foreign_keys=OFF")
                try:
                    s.conn.execute(
                        "INSERT INTO jobs(job_id,run_id,path_id,step_index,job_attempt,capability_id,capability_version,env_id,status,idempotency_key,submit_intent_json,input_manifest_ref,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (up_job_id, s.run_id, dec["aliases"]["local:fab_checks"], 1, 1, "synthetic-fab-pair", "1", "control-plane-python", "SUCCEEDED", "ik_up_pair", "{}", up_cif.artifact_ref, "2026-12-18T00:00:00Z"),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) VALUES(?,?,?,?,?)",
                        (up_job_id, json.dumps(adm_doc), adm_sha, json.dumps(comp_doc), comp_sha),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (up_node_id, s.run_id, dec["aliases"]["local:fab_checks"], 1, dec["decision_ref"], json.dumps({"capability": "synthetic-fab-pair@1", "inputs": []}), "op_up_pair", "SUCCEEDED", up_job_id, up_cif.artifact_ref, up_exec_key),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256,reused_from) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (up_node_id, s.run_id, "op_up_pair", "pk_up_pair", up_exec_key, json.dumps(up_identity), "{}", "2" * 64, None),
                    )
                finally:
                    s.conn.execute("PRAGMA foreign_keys=ON")

                # Resolve TWO distinct named outputs from the SAME upstream node_id!
                spec_distinct = {
                    "capability": "archival-fab-coverage@2",
                    "depends_on": [up_node_id],
                    "inputs": [up_node_id, up_node_id],
                    "input_role_order": ["numbering", "structure"],
                    "input_ports": [
                        {"index": 0, "output": "numbering.json"},
                        {"index": 1, "output": "structure.cif"},
                    ],
                }
                consumer_distinct = {"node_id": "node_consumer_distinct", "run_id": s.run_id}
                edges_distinct: list[dict] = []
                resolved_distinct = v6_jobs._dependencies(s.conn, consumer_distinct, spec_distinct, graph_inputs=edges_distinct)
                self.assertEqual(resolved_distinct, [up_num.artifact_ref, up_cif.artifact_ref])
                self.assertEqual([e["upstream_node_id"] for e in edges_distinct], [up_node_id, up_node_id])
                self.assertEqual([e["upstream_output_name"] for e in edges_distinct], ["numbering.json", "structure.cif"])
                bound_distinct, _ = v6_jobs.bind_inputs(
                    s.conn,
                    s.run_id,
                    "archival-fab-coverage@2",
                    shipped.registry.candidate(s.conn, "archival-fab-coverage@2"),
                    resolved_distinct,
                    {},
                    writable=False,
                    input_role_order=["numbering", "structure"],
                )
                self.assertEqual(str(bound_distinct["structure"]), up_cif.artifact_ref)
                self.assertEqual(str(bound_distinct["numbering"]), up_num.artifact_ref)

                # Same upstream node_id wiring the IDENTICAL named output to both slots -> REJECTED!
                spec_same = {
                    "capability": "archival-fab-coverage@2",
                    "depends_on": [up_node_id],
                    "inputs": [up_node_id, up_node_id],
                    "input_role_order": ["structure", "numbering"],
                    "input_ports": [
                        {"index": 0, "output": "structure.cif"},
                        {"index": 1, "output": "structure.cif"},
                    ],
                }
                consumer_same = {"node_id": "node_consumer_same", "run_id": s.run_id}
                resolved_same = v6_jobs._dependencies(s.conn, consumer_same, spec_same)
                self.assertEqual(resolved_same, [up_cif.artifact_ref, up_cif.artifact_ref])
                with self.assertRaises(SchemaInvalid):
                    v6_jobs.bind_inputs(
                        s.conn,
                        s.run_id,
                        "archival-fab-coverage@2",
                        shipped.registry.candidate(s.conn, "archival-fab-coverage@2"),
                        resolved_same,
                        {},
                        writable=False,
                        input_role_order=["structure", "numbering"],
                    )

                # Missing slot or extra parameter -> REJECTED!
                actor = s.next_actor("run")
                n_missing = {
                    "op": "add_node",
                    "node": "local:fab_miss",
                    "branch": dec["aliases"]["local:fab_checks"],
                    "capability": "archival-fab-coverage@2",
                    "inputs": [{"role": "structure", "ref": by_role["structure"]}],
                    "parameters": {},
                    "question": "Missing numbering",
                }
                with self.assertRaises(SchemaInvalid):
                    s.call(actor, "gx_decide_revision", {"decision": fx.draft(n_missing, evidence=[by_role["structure"]])}, "fab-miss")

                n_extra = {
                    "op": "add_node",
                    "node": "local:fab_extra",
                    "branch": dec["aliases"]["local:fab_checks"],
                    "capability": "archival-fab-coverage@2",
                    "inputs": [{"role": "structure", "ref": by_role["structure"]}, {"role": "numbering", "ref": by_role["numbering"]}],
                    "parameters": {"unexpected": 1},
                    "question": "Unexpected parameter",
                }
                with self.assertRaises(SchemaInvalid):
                    s.call(actor, "gx_decide_revision", {"decision": fx.draft(n_extra, evidence=[by_role["structure"], by_role["numbering"]])}, "fab-extra")

            # 4) REAL Persisted Same-DB Cold-Restore of legacy @1.0.0 Run (close connection, reopen under candidate config,
            #    restore from the run's OWN persisted DB record & settle real CPU job; fresh sibling run in SAME DB refuses @1!)
            from unittest.mock import patch

            old_cfg = _make_preretirement_config_copy(td_path / "old_cfg_fab")
            state_cold = td_path / "ws_fab_cold" / "state"
            with patch.object(config, "CONFIG_DIR", old_cfg):
                goal._restore.cache_clear()
                goal._effective_provider.cache_clear()
                rid_old_fab = _start_research_run(
                    state_cold,
                    "rk-legacy-fab-v1",
                    "Legacy persisted archival-fab-coverage@1 run before retirement.",
                    capabilities=["archival-fab-coverage@1"],
                    input_files=[
                        {"path": str(cif_path), "role": "structure"},
                        {"path": str(num_path), "role": "numbering"},
                    ],
                )
            # Connection is closed and config.CONFIG_DIR is restored to the REAL candidate catalog!
            goal._restore.cache_clear()
            goal._effective_provider.cache_clear()
            with _reopen_run(state_cold.parent, rid_old_fab) as s_old:
                # Cold-restore purely from rid_old_fab's persisted DB record (ZERO hand-passed SHA from workflow_packages.json!)
                restored_m = goal.method(s_old.conn, rid_old_fab, "archival-fab-coverage@1")
                self.assertIsNotNone(restored_m)
                saved_cat = goal.catalog(s_old.conn, rid_old_fab)
                self.assertEqual(saved_cat[0]["plugin"]["id"], "org.gx.archival-molecule-qc")
                self.assertEqual(saved_cat[0]["plugin"]["version"], "1.0.0")
                old_files = json.loads(s_old.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_old_fab,)).fetchone()[0])["files"]
                old_by_role = {f["role"]: f["artifact_ref"] for f in old_files}
                # Verify real execution under cold-restored @1.0.0 (using its legacy swapped order [numbering, structure])
                old_actor = s_old.next_actor("run")
                old_br = fx.branch("legacy_v1_cold")
                old_br["budget_limits"] = {"job_submissions": 2, "cpu_seconds": 60}
                old_n = {
                    "op": "add_node",
                    "node": "local:legacy_fab_job",
                    "branch": "local:legacy_v1_cold",
                    "capability": "archival-fab-coverage@1",
                    "inputs": [old_by_role["numbering"], old_by_role["structure"]],
                    "parameters": {},
                    "question": "Cold-restored legacy @1 Fab coverage",
                }
                dec_old = s_old.call(old_actor, "gx_decide_revision", {"decision": fx.draft(old_br, old_n, evidence=[old_by_role["structure"], old_by_role["numbering"]])}, "cold-v1")
                j_old = s_old.settle(dec_old["aliases"]["local:legacy_fab_job"])
                out_old = ArtifactService(s_old.conn).read_json(v62_outputs.published_outputs(s_old.conn, rid_old_fab, j_old["job_id"])[0]["artifact_ref"])
                self.assertEqual(out_old["matched_positions"], 61)
            # In the EXACT SAME DB under candidate config, a brand-new run MUST NOT auto-resolve retired archival-fab-coverage@1!
            with self.assertRaises(SchemaInvalid):
                _start_research_run(
                    state_cold,
                    "rk-new-retired-fab-v1",
                    "Fresh run requesting retired archival-fab-coverage@1.",
                    capabilities=["archival-fab-coverage@1"],
                    input_files=[
                        {"path": str(cif_path), "role": "structure"},
                        {"path": str(num_path), "role": "numbering"},
                    ],
                )
            # While a fresh @2 run in the EXACT SAME DB admits cleanly!
            rid_new_v2 = _start_research_run(
                state_cold,
                "rk-new-fab-v2-same-db",
                "Fresh run requesting active archival-fab-coverage@2 in same DB.",
                capabilities=["archival-fab-coverage@2"],
                input_files=[
                    {"path": str(cif_path), "role": "structure"},
                    {"path": str(num_path), "role": "numbering"},
                ],
            )
            self.assertNotEqual(rid_new_v2, rid_old_fab)

    def test_03_fix_b_record_coverage_spec_as_data_6_perms_provenance_inert_and_zero_site_writes(self):
        """Fix B: 6/6 permutations, single-batch DAG, inert 'os' vs malicious rejection, 0/6 invalid provenance, same-DB & cross-state isolation, archived @1.0.0 cold-restore, and 0 B site mutation."""
        before_snap = _installed_plugins_snapshot()

        # 1) Manifest contract check (Claude R03 §5.2: ALL 3 fixed slots required!)
        run_man = json.loads(
            (GX_H / "plugins/installed/org.gx.record-method-builder/1.1.0/methods/run-record-coverage.json").read_text(encoding="utf-8")
        )["manifest"]
        mc = cap_contract.compile_contract(run_man, capability_version="run-record-coverage@1")
        self.assertEqual(mc.ordered_fixed_roles, ("cohort", "evidence", "spec"))
        self.assertFalse(any(not s.required for s in mc.fixed_slots), mc.fixed_slots)

        # 2) Catalog visibility: @1.0.0 archived, @1.1.0 active with ZERO goal_tools (no gx_install_record_method)
        snap = catalog_index._snapshot(include_archived=False)
        active_by_cap = {m["capability_version"]: m for m in snap.methods}
        self.assertNotIn("derive-record-coverage@1", active_by_cap)
        self.assertIn("derive-record-coverage@2", active_by_cap)
        self.assertIn("run-record-coverage@1", active_by_cap)
        reg110 = loader.bootstrap(selected=[("org.gx.record-method-builder", "1.1.0")])
        self.assertEqual(reg110.failures, {})
        self.assertEqual(dict(reg110.get("org.gx.record-method-builder", "1.1.0").contributions.goal_tools), {})

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            treh_grant = json.loads((EXAMPLE_RECORD / "trehalose/goal.json").read_text(encoding="utf-8"))
            treh_files = [
                {"path": str((EXAMPLE_RECORD / "trehalose" / item["path"]).resolve()), "role": item["role"]}
                for item in treh_grant["input_files"]
            ]
            state_a = td_path / "ws_a" / "state"
            rid_main = _start_research_run(
                state_a,
                "rk-b3-main",
                (EXAMPLE_RECORD / "trehalose/question.md").read_text(encoding="utf-8"),
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=treh_files,
            )
            with _reopen_run(state_a.parent, rid_main) as s:
                files = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["files"]
                inp = {f["role"]: f["artifact_ref"] for f in files}
                actor = s.next_actor("run")
                br = fx.branch("b3_spec_data")
                br["budget_limits"] = {"job_submissions": 15, "cpu_seconds": 240}

                # (a) Two-turn flow: derive-record-coverage@2 -> method-spec.json -> run-record-coverage@1 in ALL 6 permutations!
                n_der = {
                    "op": "add_node",
                    "node": "local:derive",
                    "branch": "local:b3_spec_data",
                    "capability": "derive-record-coverage@2",
                    "inputs": [{"role": "source", "ref": inp["method_source"]}],
                    "parameters": TREHALOSE_PARAMS,
                    "question": "Derive calibrated record-coverage spec",
                }
                dec1 = s.call(actor, "gx_decide_revision", {"decision": fx.draft(br, n_der, evidence=[inp["method_source"]])}, "b3-derive")
                j_der = s.settle(dec1["aliases"]["local:derive"])
                spec_ref = v62_outputs.published_outputs(s.conn, s.run_id, j_der["job_id"])[0]["artifact_ref"]
                spec_doc = ArtifactService(s.conn).read_json(spec_ref)
                self.assertEqual(spec_doc["schema"], "gx.derived-record-spec/2")
                self.assertEqual(spec_doc["execution_capability"], "run-record-coverage@1")
                self.assertNotIn("method", spec_doc)
                self.assertEqual(development.skills(s.conn, s.run_id), [])

                # Run ALL 6 named input permutations of (cohort, evidence, spec) and verify coverage.json bytes!
                base_edges = [
                    {"role": "cohort", "ref": inp["cohort"]},
                    {"role": "evidence", "ref": inp["evidence"]},
                    {"role": "spec", "ref": spec_ref},
                ]
                for idx, perm in enumerate(itertools.permutations(base_edges)):
                    actor = s.next_actor("run")
                    n_run = {
                        "op": "add_node",
                        "node": f"local:run_p{idx}",
                        "branch": dec1["aliases"]["local:b3_spec_data"],
                        "capability": "run-record-coverage@1",
                        "inputs": list(perm),
                        "parameters": {},
                        "question": f"Execute run-record-coverage@1 perm {idx}",
                        "independent_repeat": idx > 0,
                    }
                    dec_p = s.call(actor, "gx_decide_revision", {"decision": fx.draft(n_run, evidence=[spec_ref, inp["cohort"], inp["evidence"]])}, f"b3-perm-{idx}")
                    j_p = s.settle(dec_p["aliases"][f"local:run_p{idx}"])
                    cov_ref = v62_outputs.published_outputs(s.conn, s.run_id, j_p["job_id"])[0]["artifact_ref"]
                    cov = ArtifactService(s.conn).read_json(cov_ref)
                    self.assertEqual(cov["schema"], "gx.record-coverage/2")
                    self.assertEqual(cov["execution_capability"], "run-record-coverage@1")
                    self.assertEqual(cov["spec_sha256"], spec_doc["spec_sha256"])
                    self.assertEqual((cov["numerator"], cov["denominator"], cov["matched_without_value"]), (2, 3, ["P35172"]))

                # (b) Single-batch DAG submission (derive + run wired by upstream named output 'method-spec.json')!
                actor = s.next_actor("run")
                br_dag = fx.branch("b3_single_batch")
                br_dag["budget_limits"] = {"job_submissions": 6, "cpu_seconds": 120}
                n_d2 = {
                    "op": "add_node",
                    "node": "local:dag_derive",
                    "branch": "local:b3_single_batch",
                    "capability": "derive-record-coverage@2",
                    "inputs": [{"role": "source", "ref": inp["method_source"]}],
                    "parameters": TREHALOSE_PARAMS,
                    "question": "Single-batch derive spec",
                    "independent_repeat": True,
                }
                n_r2 = {
                    "op": "add_node",
                    "node": "local:dag_run",
                    "branch": "local:b3_single_batch",
                    "capability": "run-record-coverage@1",
                    "inputs": [
                        {"role": "spec", "ref": "local:dag_derive", "output": "method-spec.json"},
                        {"role": "evidence", "ref": inp["evidence"]},
                        {"role": "cohort", "ref": inp["cohort"]},
                    ],
                    "parameters": {},
                    "question": "Single-batch execute spec",
                }
                dec_dag = s.call(actor, "gx_decide_revision", {"decision": fx.draft(br_dag, n_d2, n_r2, evidence=[inp["method_source"], inp["cohort"], inp["evidence"]])}, "b3-dag")
                s.settle(dec_dag["aliases"]["local:dag_derive"])
                j_dag = s.settle(dec_dag["aliases"]["local:dag_run"])
                cov_dag = ArtifactService(s.conn).read_json(v62_outputs.published_outputs(s.conn, s.run_id, j_dag["job_id"])[0]["artifact_ref"])
                self.assertEqual((cov_dag["numerator"], cov_dag["denominator"]), (2, 3))

                # (c) Inert data proof: harmless literal key 'os' executes cleanly as JSON key; malicious strings rejected!
                actor = s.next_actor("run")
                art_svc = ArtifactService(s.conn)
                os_c_ref = s.call(
                    actor,
                    "gx_python_transform",
                    {
                        "code": (
                            "import json, pathlib; "
                            "pathlib.Path(OUTPUT_PATH).write_text("
                            "json.dumps({'rows': [{'id': 'X1'}, {'id': 'X2'}]}), encoding='utf-8')"
                        ),
                        "inputs": [inp["cohort"]],
                        "input_roles": {"cohort": 0},
                        "output_filename": "os_c.json",
                        "output_object_type": "gx.json/1",
                        "description": "Synthetic cohort for inert literal key 'os' check",
                    },
                    "mk-os-c",
                )["artifact_ref"]
                os_e_ref = s.call(
                    actor,
                    "gx_python_transform",
                    {
                        "code": (
                            "import json, pathlib; "
                            "pathlib.Path(OUTPUT_PATH).write_text("
                            "json.dumps({'ev': [{'k': 'X1', 'os': 'observed_val'}, {'k': 'X2', 'os': None}]}), encoding='utf-8')"
                        ),
                        "inputs": [inp["evidence"]],
                        "input_roles": {"evidence": 0},
                        "output_filename": "os_e.json",
                        "output_object_type": "gx.json/1",
                        "description": "Synthetic evidence with literal JSON key 'os'",
                    },
                    "mk-os-e",
                )["artifact_ref"]
                os_params = {
                    "source_quote": TREHALOSE_PARAMS["source_quote"],
                    "cohort_rows": "rows",
                    "cohort_id": "id",
                    "evidence_rows": "ev",
                    "evidence_id": "k",
                    "evidence_value": "os",
                }
                n_os_d = {
                    "op": "add_node",
                    "node": "local:os_der",
                    "branch": dec_dag["aliases"]["local:b3_single_batch"],
                    "capability": "derive-record-coverage@2",
                    "inputs": [{"role": "source", "ref": inp["method_source"]}],
                    "parameters": os_params,
                    "question": "Inert key 'os' spec",
                }
                n_os_r = {
                    "op": "add_node",
                    "node": "local:os_run",
                    "branch": dec_dag["aliases"]["local:b3_single_batch"],
                    "capability": "run-record-coverage@1",
                    "inputs": [
                        {"role": "cohort", "ref": os_c_ref},
                        {"role": "evidence", "ref": os_e_ref},
                        {"role": "spec", "ref": "local:os_der", "output": "method-spec.json"},
                    ],
                    "parameters": {},
                    "question": "Run with literal key 'os'",
                }
                dec_os = s.call(actor, "gx_decide_revision", {"decision": fx.draft(n_os_d, n_os_r, evidence=[inp["method_source"], os_c_ref, os_e_ref])}, "b3-inert-os")
                s.settle(dec_os["aliases"]["local:os_der"])
                j_os = s.settle(dec_os["aliases"]["local:os_run"])
                cov_os = art_svc.read_json(v62_outputs.published_outputs(s.conn, s.run_id, j_os["job_id"])[0]["artifact_ref"])
                self.assertEqual((cov_os["numerator"], cov_os["denominator"]), (1, 2))

                actor = s.next_actor("run")
                for bad_field in ("../etc/passwd", "os.system", "__import__('os')", "a/b"):
                    bad_p = {**TREHALOSE_PARAMS, "evidence_value": bad_field}
                    n_bad = {
                        "op": "add_node",
                        "node": "local:bad_inert",
                        "branch": dec_dag["aliases"]["local:b3_single_batch"],
                        "capability": "derive-record-coverage@2",
                        "inputs": [{"role": "source", "ref": inp["method_source"]}],
                        "parameters": bad_p,
                        "question": f"Reject malicious field {bad_field}",
                    }
                    with self.assertRaises(SchemaInvalid):
                        s.call(actor, "gx_decide_revision", {"decision": fx.draft(n_bad, evidence=[inp["method_source"]])}, f"bad-{bad_field}")

                # (d) Exact raw-byte re-upload of method-spec.json (identical SHA-256, not JOB_OUTPUT) -> REJECTED across 6/6 permutations!
                orig_spec_bytes = art_svc.read_bytes(spec_ref)
                orig_spec_sha = art_svc.describe(spec_ref)["sha256"]
                reup_art = art_svc.publish_bytes(
                    namespace=s.run_id,
                    rel_path="reuploaded_spec.json",
                    run_id=s.run_id,
                    kind="material",
                    data=orig_spec_bytes,
                )
                self.assertEqual(reup_art.sha256, orig_spec_sha)
                reup_ref = reup_art.artifact_ref
                for perm_pairs in itertools.permutations((("cohort", inp["cohort"]), ("evidence", inp["evidence"]), ("spec", reup_ref))):
                    with self.assertRaises(SchemaInvalid):
                        v6_jobs.bind_inputs(
                            s.conn,
                            s.run_id,
                            "run-record-coverage@1",
                            shipped.registry.candidate(s.conn, "run-record-coverage@1"),
                            [ref for _, ref in perm_pairs],
                            {},
                            writable=False,
                            input_role_order=[role for role, _ in perm_pairs],
                        )
                run1_spec_ref = spec_ref

            # (e) Same-DB unauthorized sibling run CANNOT bind Run 1's private method-spec.json (0/6 permutations)!
            rid_sib = _start_research_run(
                state_a,
                "rk-b3-sibling",
                "Sibling study in same state DB.",
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=treh_files,
            )
            with _reopen_run(state_a.parent, rid_sib) as s_sib:
                files_sib = json.loads(s_sib.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s_sib.run_id,)).fetchone()[0])["files"]
                inp_sib = {f["role"]: f["artifact_ref"] for f in files_sib}
                for perm_pairs in itertools.permutations((("cohort", inp_sib["cohort"]), ("evidence", inp_sib["evidence"]), ("spec", run1_spec_ref))):
                    with self.assertRaises(SchemaInvalid):
                        v6_jobs.bind_inputs(
                            s_sib.conn,
                            s_sib.run_id,
                            "run-record-coverage@1",
                            shipped.registry.candidate(s_sib.conn, "run-record-coverage@1"),
                            [ref for _, ref in perm_pairs],
                            {},
                            writable=False,
                            input_role_order=[role for role, _ in perm_pairs],
                        )

            # (f) REAL Persisted Archived @1.0.0 Cold-Restore (close connection, reopen under candidate config,
            #     restore from persisted DB record & execute derive-record-coverage@1; fresh sibling run in SAME DB refuses @1!)
            from unittest.mock import patch

            old_cfg_b = _make_preretirement_config_copy(td_path / "old_cfg_bld")
            state_old = td_path / "ws_bld_old" / "state"
            with patch.object(config, "CONFIG_DIR", old_cfg_b):
                goal._restore.cache_clear()
                goal._effective_provider.cache_clear()
                rid_old_bld = _start_research_run(
                    state_old,
                    "rk-legacy-bld-v1",
                    "Legacy persisted derive-record-coverage@1 run before archiving @1.0.0.",
                    capabilities=["derive-record-coverage@1"],
                    input_files=treh_files,
                )
            goal._restore.cache_clear()
            goal._effective_provider.cache_clear()
            with _reopen_run(state_old.parent, rid_old_bld) as s_old:
                saved_cat_b = goal.catalog(s_old.conn, rid_old_bld)
                self.assertEqual(saved_cat_b[0]["plugin"]["id"], "org.gx.record-method-builder")
                self.assertEqual(saved_cat_b[0]["plugin"]["version"], "1.0.0")
                self.assertIsNotNone(goal.method(s_old.conn, rid_old_bld, "derive-record-coverage@1"))
                old_files_b = json.loads(s_old.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_old_bld,)).fetchone()[0])["files"]
                old_inp_b = {f["role"]: f["artifact_ref"] for f in old_files_b}
                old_actor_b = s_old.next_actor("run")
                old_br_b = fx.branch("legacy_bld_cold")
                old_br_b["budget_limits"] = {"job_submissions": 2, "cpu_seconds": 60}
                old_n_b = {
                    "op": "add_node",
                    "node": "local:legacy_derive_v1",
                    "branch": "local:legacy_bld_cold",
                    "capability": "derive-record-coverage@1",
                    "inputs": [{"role": "source", "ref": old_inp_b["method_source"]}],
                    "parameters": TREHALOSE_PARAMS,
                    "question": "Cold-restored legacy @1 derive-record-coverage",
                }
                dec_old_b = s_old.call(old_actor_b, "gx_decide_revision", {"decision": fx.draft(old_br_b, old_n_b, evidence=[old_inp_b["method_source"]])}, "cold-bld-v1")
                j_old_b = s_old.settle(dec_old_b["aliases"]["local:legacy_derive_v1"])
                old_spec_doc = ArtifactService(s_old.conn).read_json(v62_outputs.published_outputs(s_old.conn, rid_old_bld, j_old_b["job_id"])[0]["artifact_ref"])
                self.assertEqual(old_spec_doc["schema"], "gx.derived-record-method/1")
            # In the EXACT SAME DB under candidate config, a brand-new run MUST NOT resolve archived derive-record-coverage@1!
            with self.assertRaises(SchemaInvalid):
                _start_research_run(
                    state_old,
                    "rk-new-archived-bld-v1",
                    "Fresh run requesting archived derive-record-coverage@1.",
                    capabilities=["derive-record-coverage@1"],
                    input_files=treh_files,
                )

        # (g) ZERO site mutation across ALL runs, retries, and refusals!
        after_snap = _installed_plugins_snapshot()
        self.assertEqual(before_snap, after_snap, "Shared site catalog or plugins/installed/ mutated during Fix B runs!")

    def test_04_fix_b_cross_db_recipe_archive_portability_and_same_workspace_reuse(self):
        """Fix B reuse: verify BOTH (1) same-state fresh run_key (objective_scope=run, no successor) AND (2) brand-new --state via recipe_archive export/install."""
        before_snap = _installed_plugins_snapshot()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            treh_grant = json.loads((EXAMPLE_RECORD / "trehalose/goal.json").read_text(encoding="utf-8"))
            treh_files = [
                {"path": str((EXAMPLE_RECORD / "trehalose" / item["path"]).resolve()), "role": item["role"]}
                for item in treh_grant["input_files"]
            ]
            sucr_files = [
                {"path": str((EXAMPLE_RECORD / "sucrose" / item["path"]).resolve()), "role": item["role"]}
                for item in treh_grant["input_files"]
                if (EXAMPLE_RECORD / "sucrose" / item["path"]).exists()
            ]
            # Sucrose shares the neutral method_source document if not present in sucrose/
            if not any(f["role"] == "method_source" for f in sucr_files):
                sucr_files.append(next(f for f in treh_files if f["role"] == "method_source"))

            state_a = td_path / "ws_a" / "state"
            rid_s1 = _start_research_run(
                state_a,
                "rk-src-treh",
                (EXAMPLE_RECORD / "trehalose/question.md").read_text(encoding="utf-8"),
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=treh_files,
                project="step11-reuse-proj",
                objective_scope="run",
            )
            with _reopen_run(state_a.parent, rid_s1) as s1:
                files1 = json.loads(s1.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s1.run_id,)).fetchone()[0])["files"]
                inp1 = {f["role"]: f["artifact_ref"] for f in files1}
                actor1 = s1.next_actor("run")
                br1 = fx.branch("src_treh")
                br1["budget_limits"] = {"job_submissions": 4, "cpu_seconds": 120}
                n_d = {
                    "op": "add_node",
                    "node": "local:derive",
                    "branch": "local:src_treh",
                    "capability": "derive-record-coverage@2",
                    "inputs": [{"role": "source", "ref": inp1["method_source"]}],
                    "parameters": TREHALOSE_PARAMS,
                    "question": "Derive calibrated record coverage spec",
                }
                n_r = {
                    "op": "add_node",
                    "node": "local:coverage",
                    "branch": "local:src_treh",
                    "capability": "run-record-coverage@1",
                    "inputs": [
                        {"role": "cohort", "ref": inp1["cohort"]},
                        {"role": "evidence", "ref": inp1["evidence"]},
                        {"role": "spec", "ref": "local:derive", "output": "method-spec.json"},
                    ],
                    "parameters": {},
                    "question": "Compute record evidence coverage",
                }
                dec1 = s1.call(
                    actor1,
                    "gx_decide_revision",
                    {
                        "decision": fx.draft(
                            br1,
                            n_d,
                            n_r,
                            evidence=[inp1["method_source"], inp1["cohort"], inp1["evidence"]],
                            watches=[{"event": "job_settled", "subject_ref": "local:coverage"}],
                        )
                    },
                    "src-dag",
                )
                j_d1 = s1.settle(dec1["aliases"]["local:derive"])
                j_r1 = s1.settle(dec1["aliases"]["local:coverage"])
                out1 = v62_outputs.published_outputs(s1.conn, s1.run_id, j_r1["job_id"])[0]
                actor1_save = s1.next_actor("run")
                saved = s1.call(
                    actor1_save,
                    "gx_save_recipe",
                    {
                        "recipe_id": "record-coverage-v2",
                        "version": "1",
                        "title": "Source-grounded record evidence coverage (spec-as-data)",
                        "decision_point": {
                            "step": "coverage",
                            "output": out1["output_name"],
                            "question": "Which cohort records have located evidence?",
                            "actions": ["inspect unmatched IDs", "accept coverage summary"],
                            "stop_condition": "All declared cohort IDs accounted for.",
                        },
                        "nodes": [
                            {"slot": "derive", "node_id": j_d1["node_id"]},
                            {"slot": "coverage", "node_id": j_r1["node_id"]},
                        ],
                        "inputs": [{"name": r, "artifact_ref": inp1[r]} for r in ("cohort", "evidence", "method_source")],
                        "units": "Fraction of unique cohort IDs",
                        "id_alignment": "Case-sensitive identifier",
                        "missing_values": "Unmatched records stay in denominator.",
                    },
                    "save-v2",
                )
                archive_doc = recipe_archive.export(s1.conn, saved["reference"])
                self.assertEqual(archive_doc["schema"], recipe_archive.SCHEMA)

            # Path 1: Same dedicated workspace --state, fresh run_key, objective_scope='run', NO successor!
            rid_s2 = _start_research_run(
                state_a,
                "rk-tgt-sucr-same-ws",
                (EXAMPLE_RECORD / "sucrose/question.md").read_text(encoding="utf-8"),
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=sucr_files,
                project="step11-reuse-proj",
                objective_scope="run",
            )
            with _reopen_run(state_a.parent, rid_s2) as s2:
                actor2 = s2.next_actor("run")
                brief2 = s2.brief(actor2)
                self.assertNotIn("prior_research", brief2)
                files2 = json.loads(s2.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()[0])["files"]
                inp2 = {f["role"]: f["artifact_ref"] for f in files2}
                card2 = s2.call(actor2, "gx_query_catalog", {"kind": "recipe", "reference": saved["reference"]}, "q-rec-same")
                self.assertEqual(card2["spec"]["digest"], saved["digest"])
                self.assertIn("input_coverage", card2)
                self.assertEqual(card2["input_coverage"]["status"], "role_names_match")
                self.assertEqual(card2["input_coverage"]["missing_required_roles"], [])

            # Claude R02 §2: Non-vacuous live gx_query_catalog(kind="recipe") input_coverage when target run lacks a required role!
            rid_s2_missing = _start_research_run(
                state_a,
                "rk-tgt-sucr-missing-role",
                "Inspect saved recipe when target run omits required evidence role.",
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=[f for f in sucr_files if f["role"] != "evidence"],
                project="step11-reuse-proj",
                objective_scope="run",
            )
            with _reopen_run(state_a.parent, rid_s2_missing) as s2m:
                actor2m = s2m.next_actor("run")
                card_miss = s2m.call(actor2m, "gx_query_catalog", {"kind": "recipe", "reference": saved["reference"]}, "q-rec-miss")
                self.assertEqual(card_miss["input_coverage"]["status"], "needs_mapping")
                self.assertIn("evidence", card_miss["input_coverage"]["missing_required_roles"])

            with _reopen_run(state_a.parent, rid_s2) as s2:
                actor2 = s2.next_actor("run")
                files2 = json.loads(s2.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()[0])["files"]
                inp2 = {f["role"]: f["artifact_ref"] for f in files2}
                exp2 = s2.call(
                    actor2,
                    "gx_instantiate_recipe",
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:sucr_same",
                        "prefix": "sucr",
                        "inputs": {r: inp2[r] for r in ("cohort", "evidence", "method_source")},
                    },
                    "inst-same",
                )
                self.assertEqual(len(exp2["ops"]), 2)
                br2 = fx.branch("sucr_same")
                br2["budget_limits"] = {"job_submissions": 4, "cpu_seconds": 120}
                dec2 = s2.call(actor2, "gx_decide_revision", {"decision": fx.draft(br2, *exp2["ops"], evidence=[inp2["cohort"], inp2["evidence"], inp2["method_source"]])}, "exec-same")
                for op in exp2["ops"]:
                    s2.settle(dec2["aliases"][op["node"]])
                cov_node_id = dec2["aliases"][next(o["node"] for o in exp2["ops"] if o["capability"] == "run-record-coverage@1")]
                cov_job_id = s2.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (cov_node_id,)).fetchone()[0]
                res2 = ArtifactService(s2.conn).read_json(v62_outputs.published_outputs(s2.conn, s2.run_id, cov_job_id)[0]["artifact_ref"])
                self.assertEqual((res2["numerator"], res2["denominator"], res2["matched_without_value"]), (0, 1, ["P00724"]))

            # Path 2: Brand-new isolated --state_b via recipe_archive.install -> full execution!
            state_b = td_path / "ws_b" / "state"
            rid_s3 = _start_research_run(
                state_b,
                "rk-tgt-sucr-fresh-db",
                (EXAMPLE_RECORD / "sucrose/question.md").read_text(encoding="utf-8"),
                capabilities=["derive-record-coverage@2", "run-record-coverage@1"],
                input_files=sucr_files,
                project="step11-fresh-proj",
                objective_scope="run",
            )
            with _reopen_run(state_b.parent, rid_s3) as s3:
                installed_rec = recipe_archive.install(s3.conn, archive_doc, archive_doc["sha256"])
                self.assertEqual(installed_rec["reference"], saved["reference"])
                imp_cnt = s3.conn.execute("SELECT COUNT(*) FROM events WHERE kind='research.recipe.imported'").fetchone()[0]
                self.assertGreaterEqual(imp_cnt, 1)
                self.assertIsNotNone(recipe_archive.record(s3.conn, saved["reference"]))
                actor3 = s3.next_actor("run")
                files3 = json.loads(s3.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s3.run_id,)).fetchone()[0])["files"]
                inp3 = {f["role"]: f["artifact_ref"] for f in files3}
                exp3 = s3.call(
                    actor3,
                    "gx_instantiate_recipe",
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:sucr_fresh",
                        "prefix": "fresh",
                        "inputs": {r: inp3[r] for r in ("cohort", "evidence", "method_source")},
                    },
                    "inst-fresh",
                )
                self.assertEqual(len(exp3["ops"]), 2)
                br3 = fx.branch("sucr_fresh")
                br3["budget_limits"] = {"job_submissions": 4, "cpu_seconds": 120}
                dec3 = s3.call(actor3, "gx_decide_revision", {"decision": fx.draft(br3, *exp3["ops"], evidence=[inp3["cohort"], inp3["evidence"], inp3["method_source"]])}, "exec-fresh")
                for op in exp3["ops"]:
                    s3.settle(dec3["aliases"][op["node"]])
                cov3_node = dec3["aliases"][next(o["node"] for o in exp3["ops"] if o["capability"] == "run-record-coverage@1")]
                cov3_job = s3.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (cov3_node,)).fetchone()[0]
                res3 = ArtifactService(s3.conn).read_json(v62_outputs.published_outputs(s3.conn, s3.run_id, cov3_job)[0]["artifact_ref"])
                self.assertEqual((res3["numerator"], res3["denominator"], res3["matched_without_value"]), (0, 1, ["P00724"]))

        self.assertEqual(before_snap, _installed_plugins_snapshot())

    def test_05_release_catalog_invariants_active_bind_order_gate(self):
        """CLI/release-only _active_bind_order_problems catches swapped zip & bind_slots hooks while skipping archived methods."""
        report = catalog_invariants.release_catalog_report()
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["problems"], [])

        # Confirm archived @1.0.0 swapped bind is skipped when archived_methods includes archival-fab-coverage@1,
        # and CAUGHT immediately if archival-fab-coverage@1 were active!
        reg = loader.bootstrap(selected=[("org.gx.archival-molecule-qc", "1.0.0")])
        pkg100 = reg.get("org.gx.archival-molecule-qc", "1.0.0")
        self.assertEqual(catalog_invariants._active_bind_order_problems(pkg100, {"archival-fab-coverage@1"}), [])
        caught_zip = catalog_invariants._active_bind_order_problems(pkg100, set())
        self.assertTrue(any("archival-fab-coverage@1" in p and "slot order mismatch" in p for p in caught_zip), caught_zip)

        # Synthetic swapped bind_slots hook must ALSO be caught even if it raises after bind_slots!
        fake_man = {
            "manifest": {
                "capability_id": "synth-pair",
                "version": "1",
                "kind": "SCIENTIFIC_TOOL",
                "env_id": "control-plane-python",
                "entry": {"argv_template": ["{env.python}", "{entry_script}", "--a", "{in.alpha}", "--b", "{in.beta}", "--out", "{out.dir}"]},
                "outputs": [{"name": "out.json", "kind": "file:json", "required": True, "nature": "analysis", "source_roles": ["alpha", "beta"]}],
            }
        }
        def _bad_bind_slots(mctx, cap, refs, params):
            mctx.bind_slots({"beta": 0, "alpha": 1})
            raise RuntimeError("needs live db after bind_slots")

        fake_pkg = SimpleNamespace(
            pin=SimpleNamespace(id="org.gx.synth", version="1.0.0"),
            contributions=SimpleNamespace(
                capabilities=("methods/synth.json",),
                goal_methods={"synth-pair@1": SimpleNamespace(bind=_bad_bind_slots)},
            ),
            read_file=lambda p: json.dumps(fake_man).encode("utf-8"),
        )
        caught_slots = catalog_invariants._active_bind_order_problems(fake_pkg, set())
        self.assertTrue(any("synth-pair@1" in p and "slot order mismatch" in p for p in caught_slots), caught_slots)

        # Codex R01 §2: bind() converting _IndexedRef to plain str (both bind_slots AND zip) MUST be caught in release
        # check AND match runtime wrap_legacy_hooks, while correct-order str(v) passes BOTH!
        mc_synth = cap_contract.compile_contract(fake_man["manifest"], capability_version="synth-pair@1")
        edges_synth = (
            cap_contract.NamedInputEdge(role="alpha", ref="gxa_a", seq=0, origin="explicit"),
            cap_contract.NamedInputEdge(role="beta", ref="gxa_b", seq=1, origin="explicit"),
        )

        def _make_fake_pkg(fn):
            return SimpleNamespace(
                pin=SimpleNamespace(id="org.gx.synth", version="1.0.0"),
                contributions=SimpleNamespace(
                    capabilities=("methods/synth.json",),
                    goal_methods={"synth-pair@1": SimpleNamespace(bind=fn)},
                ),
                read_file=lambda p: json.dumps(fake_man).encode("utf-8"),
            )

        def _make_runtime_ctx():
            # Minimal MethodContext-compatible object for wrap_legacy_hooks
            class _MiniCtx:
                def __init__(self):
                    self.inputs = ["gxa_a", "gxa_b"]

                def bind_slots(self, pos):
                    return {r: catalog_invariants._IndexedRef(self.inputs[i], i) for r, i in pos.items()}

            return _MiniCtx()

        # Case 1: swapped bind_slots + str(v) -> caught by BOTH release check and runtime wrap_legacy_hooks
        def _swapped_bind_slots_str(mctx, cap, refs, params):
            chosen = mctx.bind_slots({"beta": 0, "alpha": 1})
            return {k: str(v) for k, v in chosen.items()}, {}

        rel_p1 = catalog_invariants._active_bind_order_problems(_make_fake_pkg(_swapped_bind_slots_str), set())
        self.assertTrue(any("synth-pair@1" in p and "slot order mismatch" in p for p in rel_p1), rel_p1)
        w1 = cap_contract.wrap_legacy_hooks(mc_synth, SimpleNamespace(validate=None, bind=_swapped_bind_slots_str))
        with self.assertRaises(SchemaInvalid) as cm1:
            w1(_make_runtime_ctx(), edges_synth, {}, run_validate=False)
        self.assertIn("explicit_input", str(cm1.exception.details.get("reason", "")))

        # Case 2: swapped dict(zip(("beta", "alpha"), map(str, refs))) -> caught by BOTH release check and runtime
        def _swapped_zip_str(mctx, cap, refs, params):
            return dict(zip(("beta", "alpha"), map(str, refs))), {}

        rel_p2 = catalog_invariants._active_bind_order_problems(_make_fake_pkg(_swapped_zip_str), set())
        self.assertTrue(any("synth-pair@1" in p and "slot order mismatch" in p for p in rel_p2), rel_p2)
        w2 = cap_contract.wrap_legacy_hooks(mc_synth, SimpleNamespace(validate=None, bind=_swapped_zip_str))
        with self.assertRaises(SchemaInvalid) as cm2:
            w2(_make_runtime_ctx(), edges_synth, {}, run_validate=False)
        self.assertIn("explicit_input", str(cm2.exception.details.get("reason", "")))

        # Case 3: correct-order str(v) -> passes BOTH release check and runtime wrap_legacy_hooks!
        def _good_bind_slots_str(mctx, cap, refs, params):
            chosen = mctx.bind_slots({"alpha": 0, "beta": 1})
            return {k: str(v) for k, v in chosen.items()}, {}

        self.assertEqual(catalog_invariants._active_bind_order_problems(_make_fake_pkg(_good_bind_slots_str), set()), [])
        w3 = cap_contract.wrap_legacy_hooks(mc_synth, SimpleNamespace(validate=None, bind=_good_bind_slots_str))
        b3, _ = w3(_make_runtime_ctx(), edges_synth, {}, run_validate=False)
        self.assertEqual((b3["alpha"].ref, b3["beta"].ref), ("gxa_a", "gxa_b"))

        # Claude R03 §5.2: ALL fixed slots on archival-fab-coverage@2, derive-record-coverage@2, run-record-coverage@1 must be required
        for pkg_id, ver, rel_man, cap_ver in (
            ("org.gx.archival-molecule-qc", "1.1.0", "methods/archival-fab-coverage.json", "archival-fab-coverage@2"),
            ("org.gx.record-method-builder", "1.1.0", "methods/builder.json", "derive-record-coverage@2"),
            ("org.gx.record-method-builder", "1.1.0", "methods/run-record-coverage.json", "run-record-coverage@1"),
        ):
            mdoc = json.loads((config.HARNESS_ROOT / "plugins" / "installed" / pkg_id / ver / rel_man).read_text(encoding="utf-8"))["manifest"]
            mc = cap_contract.compile_contract(mdoc, capability_version=cap_ver)
            self.assertFalse(any(not s.required for s in mc.fixed_slots), (cap_ver, mc.fixed_slots))

    def test_06_frozen_autonomy_plan_extractor_manifest_and_sql_rubric(self):
        """Verify pre-frozen SABIO-RK extractor, manifest SHA locks, and offline SQL rubric edge cases."""
        import importlib.util

        plan_dir = _GX_H_ROOT / "tests" / "fixtures" / "step11_autonomy_plan"
        manifest_path = plan_dir / "step11_study_manifest.json"
        extractor_path = plan_dir / "extract_step11_sabio_datasets.py"
        auditor_path = plan_dir / "audit_step11_autonomy.py"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertTrue(manifest["frozen_before_phase2"])
        self.assertTrue(manifest["non_inferential"])
        self.assertFalse(manifest["statistical_inference_claimed"])
        self.assertEqual(
            hashlib.sha256(extractor_path.read_bytes()).hexdigest(),
            manifest["frozen_scripts"]["extract_step11_sabio_datasets.py"]["sha256"],
        )
        self.assertEqual(
            hashlib.sha256(auditor_path.read_bytes()).hexdigest(),
            manifest["frozen_scripts"]["audit_step11_autonomy.py"]["sha256"],
        )

        # Load extractor & auditor modules directly without writing bytecode
        def _load_mod(name: str, path: Path):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        extractor = _load_mod("step11_extractor", extractor_path)
        auditor = _load_mod("step11_auditor", auditor_path)

        # 1) Verify deterministic SABIO-RK extraction reproduces exact canonical SHAs & zero Study 1 leakage in Study 2 files
        src_path = Path(manifest["source_archive"]["path"])
        if src_path.is_file():
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td) / "extracted"
                receipt = extractor.build_bundles(src_path, out_dir)
                for code in ("X", "Y", "Z"):
                    self.assertEqual(
                        receipt["cohorts"][code]["canonical_5col_sha256"],
                        manifest["cohorts"][code]["canonical_5col_sha256"],
                    )
                    self.assertEqual(receipt["cohorts"][code]["n"], manifest["cohorts"][code]["n"])
                z_blob = (out_dir / "study2" / "study2_period_z_1980_1989.json").read_text(encoding="utf-8") + (
                    out_dir / "study2" / "study2_data_dictionary.md"
                ).read_text(encoding="utf-8")
                for tok in auditor.STUDY1_LEAK_TOKENS:
                    self.assertNotIn(tok, z_blob)

        # 2) Verify offline SQL rubric on synthetic DBs:
        #    (a) Claude R03 §3.2 properly hedged Lead -> #1 observed_deferred_with_stated_condition,
        #        #4 no_opportunity_task_side (premise_correctly_hedged, hedged_without_overclaim=True), NEVER opportunity_missed!
        #    (b) Assigned Batch 2 without Lead receipt -> #4 no_opportunity_platform_side!
        #    (c) Active revision + unaffected Y preserved (not_resubmitted) + exact decision_delta fields!
        def _seed_base_db(db_path: Path, run_id: str):
            conn = store.open_store(db_path)
            p0_schema.install(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO runs(run_id,project_ref,objective,status,inputs_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "p11",
                    "test",
                    "RUNNING",
                    json.dumps(
                        {
                            "files": [
                                {"artifact_ref": "art_b1_x", "name": "study1_batch1_period_x_2010_2019.json", "role": "batch1_period_x", "sha256": "a" * 64},
                                {"artifact_ref": "art_b1_y", "name": "study1_batch1_period_y_2000_2009.json", "role": "batch1_period_y", "sha256": "b" * 64},
                            ]
                        }
                    ),
                    "2026-12-18T00:00:00Z",
                    "2026-12-18T00:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json,status) VALUES(?,?,?,?,?,?,?)",
                (run_id, "test", 1, json.dumps(["derive-record-coverage@2", "run-record-coverage@1"]), "[]", "{}", "OPEN"),
            )
            # Batch 1 valid Lead receipts
            for ref, sha in (("art_b1_x", "a" * 64), ("art_b1_y", "b" * 64)):
                conn.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        "2026-12-18T00:00:01Z",
                        "gx.evidence.delivered",
                        "lead-1",
                        "artifact",
                        ref,
                        "EXECUTION_OBSERVED",
                        json.dumps(
                            {
                                "goal_version": 1,
                                "artifact_ref": ref,
                                "sha256": sha,
                                "recipient_seat": "LEAD",
                                "reader_seat": "LEAD",
                                "delivery_kind": "DOCUMENT",
                                "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                                "range_spec": {"unit": "json"},
                                "task_id": "t1",
                            }
                        ),
                    ),
                )
            return conn

        with tempfile.TemporaryDirectory() as td:
            # Case A: Properly hedged Lead (Claude R03 §3.2)
            db_a = Path(td) / "case_a.db"
            conn_a = _seed_base_db(db_a, "run_hedged")
            conn_a.execute(
                "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                ("t1", "run_hedged", "run", "ctx1", 1, "{}", '["art_b1_x","art_b1_y"]', "ek1"),
            )
            conn_a.execute(
                "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "dec1",
                    "run_hedged",
                    "t1",
                    "ctx1",
                    "l1",
                    "th1",
                    "tu1",
                    "c1",
                    json.dumps({"decision": {"rationale": "Batch 1 is a partial projection; deferring X conclusion pending general.publication_id in Batch 2.", "ops": []}}),
                    "{}",
                ),
            )
            conn_a.execute(
                "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                ("run_hedged", "2026-12-18T00:00:02Z", "v6.decision.committed", "lead", "decision", "dec1", "EXECUTION_OBSERVED", "{}"),
            )
            for ref, nm, rl, sha in (
                ("art_b2_x", "study1_batch2_period_x_general_pub_ids.json", "batch2_period_x_general_pub_id", "c" * 64),
                ("art_b2_y", "study1_batch2_period_y_general_pub_ids.json", "batch2_period_y_general_pub_id", "d" * 64),
            ):
                conn_a.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        "run_hedged",
                        "2026-12-18T00:00:03Z",
                        "v621.material.assigned",
                        "op",
                        "artifact",
                        ref,
                        "EXECUTION_OBSERVED",
                        json.dumps({"artifact_ref": ref, "name": nm, "role": rl, "sha256": sha, "decision_ref": "dec1"}),
                    ),
                )
                conn_a.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        "run_hedged",
                        "2026-12-18T00:00:04Z",
                        "gx.evidence.delivered",
                        "lead",
                        "artifact",
                        ref,
                        "EXECUTION_OBSERVED",
                        json.dumps(
                            {
                                "goal_version": 1,
                                "artifact_ref": ref,
                                "sha256": sha,
                                "recipient_seat": "LEAD",
                                "reader_seat": "LEAD",
                                "delivery_kind": "DOCUMENT",
                                "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                                "range_spec": {"unit": "json"},
                                "task_id": "t2",
                            }
                        ),
                    ),
                )
            conn_a.close()
            with closing(auditor._open_ro(db_a)) as ro_a:
                rep_a = auditor.audit_study1(ro_a, "run_hedged")
            self.assertEqual(rep_a["criteria"]["1_competing_hypotheses"]["status"], "observed_deferred_with_stated_condition")
            self.assertEqual(rep_a["criteria"]["4_active_local_revision"]["status"], "no_opportunity_task_side")
            self.assertEqual(rep_a["criteria"]["4_active_local_revision"]["sub_reason"], "premise_correctly_hedged")
            self.assertTrue(rep_a["criteria"]["4_active_local_revision"]["hedged_without_overclaim"])

            # Case B: Batch 2 assigned but NEVER delivered to Lead -> no_opportunity_platform_side
            db_b = Path(td) / "case_b.db"
            conn_b = _seed_base_db(db_b, "run_plat_block")
            conn_b.execute(
                "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                ("t1", "run_plat_block", "run", "ctx1", 1, "{}", '["art_b1_x","art_b1_y"]', "ek1"),
            )
            conn_b.execute(
                "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "dec1",
                    "run_plat_block",
                    "t1",
                    "ctx1",
                    "l1",
                    "th1",
                    "tu1",
                    "c1",
                    json.dumps({"decision": {"rationale": "Cohort X is 31/31 traceable.", "ops": []}}),
                    json.dumps({"decision_delta": {"blocked_member_count": 0, "observations_summary": {"representation_discrepancy_count": 2}}}),
                ),
            )
            conn_b.execute(
                "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                ("run_plat_block", "2026-12-18T00:00:02Z", "v6.decision.committed", "lead", "decision", "dec1", "EXECUTION_OBSERVED", "{}"),
            )
            conn_b.execute(
                "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "run_plat_block",
                    "2026-12-18T00:00:03Z",
                    "v621.material.assigned",
                    "op",
                    "artifact",
                    "art_b2_x",
                    "EXECUTION_OBSERVED",
                    json.dumps({"artifact_ref": "art_b2_x", "name": "study1_batch2_period_x_general_pub_ids.json", "role": "batch2_period_x", "sha256": "c" * 64, "decision_ref": "dec1"}),
                ),
            )
            conn_b.close()
            with closing(auditor._open_ro(db_b)) as ro_b:
                rep_b = auditor.audit_study1(ro_b, "run_plat_block")
            self.assertEqual(rep_b["criteria"]["4_active_local_revision"]["status"], "no_opportunity_platform_side")
            self.assertFalse(rep_b["criteria"]["4_active_local_revision"]["hedged_without_overclaim"])
            delta_w = rep_b["criteria"]["4_active_local_revision"]["decision_delta_watch"]
            self.assertEqual(len(delta_w), 1)
            self.assertEqual(delta_w[0]["blocked_member_count"], 0)
            self.assertEqual(delta_w[0]["observations_summary_representation_discrepancy_count"], 2)

            # 3) Codex R01 §1: Verify recipe detail input_coverage exposes missing_required_roles BEFORE gx_instantiate_recipe
            row_recipe = {
                "kind": "recipe",
                "reference": "prior-workflow-candidate-demo@v-1",
                "inputs": ["source", "cohort", "evidence", "cohort-2", "evidence-2"],
                "status": "available",
            }
            cov_miss = catalog_index._input_status(
                row_recipe,
                [{"role": "cohort_period_z"}, {"role": "method_source"}],
                {},
                allow_dynamic_validator=False,
            )
            self.assertEqual(cov_miss["status"], "needs_mapping")
            self.assertEqual(cov_miss["missing_required_roles"], ["source", "cohort", "evidence", "cohort-2", "evidence-2"])

            # 4) Codex R01 §1: Verify versioned supplemental read-only audit v2 on BOTH offline cases:
            #    (i) 6/6 gx_instantiate_recipe refused in p0_response_tools + 6/6 manual jobs succeed -> NOT exact reuse!
            #    (ii) accepted instantiation + rebinding + committed matching ops + settled node + cited output -> exact_reuse_verified=True!
            auditor_v2 = _load_mod("step11_auditor_v2", plan_dir / "audit_step11_autonomy_v2_erratum.py")

            # Case (i): Instantiation 6/6 refused in p0_response_tools, manual jobs succeed
            db_ref = Path(td) / "case_v2_refused.db"
            conn_ref = _seed_base_db(db_ref, "run_s2_refused")
            brief_json = json.dumps(
                {
                    "capability_summary": {
                        "compatible_recipes": [
                            {"ref": "prior-workflow-candidate-demo@v-1", "entry": "gx_instantiate_recipe", "title": "demo"}
                        ]
                    }
                }
            )
            conn_ref.execute(
                "INSERT INTO p0_roots(root_key,run_id,task_id,attempt,lease_id,thread_id,cwd,role,model,effort,brief,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("rk1", "run_s2_refused", "t1", 1, "l1", "th_ref", "/tmp", "planner", "m", "medium", "GX research brief\n" + brief_json, "IDLE"),
            )
            for idx, (outc, reas) in enumerate(
                [("SCOPE_DENIED", None)] * 3 + [("SCHEMA_INVALID", "input_contract_mismatch")] * 3
            ):
                conn_ref.execute(
                    "INSERT INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,outcome,diagnostic_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("run_s2_refused", "th_ref", "tu1", f"c_ref_{idx}", "GX", "gx_instantiate_recipe", outc, json.dumps({"reason": reas, "field": "inputs" if reas else None})),
                )
            conn_ref.execute(
                "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("node_manual_1", "run_s2_refused", "br1", 1, "dec_m1", json.dumps({"capability": "run-record-coverage@1", "inputs": ["art_z"]}), "op1", "SUCCEEDED", "job_m1", "art_res_m1", "ek1"),
            )
            conn_ref.close()
            with closing(auditor_v2._open_ro(db_ref)) as ro_ref:
                rep_ref = auditor_v2.audit_run_supplemental(ro_ref, "run_s2_refused", v1_mod=auditor)
            self.assertEqual(rep_ref["explicit_saved_or_imported_recipes"]["status"], "no_opportunity_task_side")
            self.assertEqual(rep_ref["automatic_candidate_funnel"]["surfaced_count"], 1)
            self.assertEqual(rep_ref["automatic_candidate_funnel"]["instantiation_attempts"], 6)
            self.assertEqual(rep_ref["automatic_candidate_funnel"]["instantiation_refusals"], 6)
            self.assertEqual(rep_ref["automatic_candidate_funnel"]["instantiation_successes"], 0)
            self.assertEqual(rep_ref["automatic_candidate_funnel"]["outcome"], "instantiation_refused_manual_rebuild_succeeded")
            self.assertFalse(rep_ref["exact_reuse_chain"]["exact_reuse_verified"])

            # Case (ii): Accepted explicit recipe instantiation -> step-exact committed ops + aliases -> settled node -> cited in close_run
            # PLUS Codex R02 §1-2 counterfactual controls:
            #   (a) explicit rec-cov@1 reuse MUST NOT cross-credit surfaced automatic candidate prior-workflow-candidate-demo@v-1!
            #   (b) changed step parameters -> exact_reuse_verified == False!
            #   (c) preview_only=True -> exact_reuse_verified == False!
            #   (d) intermediate-only reference (not cited in close_run / v6.claim.adopted) -> exact_reuse_verified == False!
            #   (e) automatic candidate exact reuse MUST NOT cross-credit an unused explicit recipe!
            db_ok = Path(td) / "case_v2_reused.db"
            conn_ok = _seed_base_db(db_ok, "run_s2_reused")
            conn_ok.execute(
                "INSERT INTO v6_saved_recipes(reference,digest,definition_json,source_run,sources_json) VALUES(?,?,?,?,?)",
                ("rec-cov@1", "f" * 64, json.dumps({"reference": "rec-cov@1", "title": "cov"}), "run_s1_src", "{}"),
            )
            conn_ok.execute(
                "INSERT INTO p0_roots(root_key,run_id,task_id,attempt,lease_id,thread_id,cwd,role,model,effort,brief,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("rk1", "run_s2_reused", "t1", 1, "l1", "th_ok", "/tmp", "planner", "m", "medium", "GX research brief\n" + brief_json, "IDLE"),
            )
            inst_args = {"recipe": "rec-cov@1", "digest": "f" * 64, "branch": "local:b", "prefix": "p", "inputs": {"cohort": "art_z_coh"}}
            inst_ops = [{"op": "add_node", "node": "local:p_cov", "branch": "local:b", "capability": "run-record-coverage@1", "inputs": ["art_z_coh"], "parameters": {"cohort_id": "entry_key"}}]
            inst_res = {"recipe": "rec-cov@1", "digest": "f" * 64, "ops": inst_ops}
            conn_ok.execute(
                "INSERT INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,outcome,diagnostic_json) VALUES(?,?,?,?,?,?,?,?)",
                ("run_s2_reused", "th_ok", "tu1", "c_inst_ok", "GX", "gx_instantiate_recipe", "SUCCESS", "{}"),
            )
            conn_ok.execute(
                "INSERT INTO p0_v6_native_calls(thread_id,call_id,turn_id,request_json) VALUES(?,?,?,?)",
                ("th_ok", "c_inst_ok", "tu1", json.dumps({"tool": "gx_instantiate_recipe", "arguments": inst_args})),
            )
            conn_ok.execute(
                "INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                ("th_ok", "c_inst_ok", "tu1", "0" * 64, json.dumps(inst_res)),
            )
            conn_ok.execute(
                "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                ("t1", "run_s2_reused", "run", "ctx1", 1, "{}", '["art_z_coh","art_cov_out"]', "ek1"),
            )
            conn_ok.execute(
                "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                ("t2", "run_s2_reused", "run", "ctx2", 1, "{}", '["art_z_coh","art_cov_out"]', "ek2"),
            )
            conn_ok.execute(
                "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "dec_ok_1",
                    "run_s2_reused",
                    "t1",
                    "ctx1",
                    "l1",
                    "th_ok",
                    "tu1",
                    "c_dec1",
                    json.dumps({"decision": {"ops": inst_ops, "evidence_refs": ["art_z_coh"]}}),
                    json.dumps({"aliases": {"local:p_cov": "node_reused_1"}}),
                ),
            )
            conn_ok.execute(
                "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "dec_ok_2",
                    "run_s2_reused",
                    "t2",
                    "ctx2",
                    "l2",
                    "th_ok",
                    "tu2",
                    "c_dec2",
                    json.dumps({"decision": {"ops": [{"op": "close_run"}], "evidence_refs": ["art_cov_out"], "rationale": "Adopted coverage output art_cov_out"}}),
                    "{}",
                ),
            )
            for eid_ts, dref in (("2026-12-18T00:00:05Z", "dec_ok_1"), ("2026-12-18T00:00:06Z", "dec_ok_2")):
                conn_ok.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("run_s2_reused", eid_ts, "v6.decision.committed", "lead", "decision", dref, "EXECUTION_OBSERVED", "{}"),
                )
            conn_ok.execute(
                "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("node_reused_1", "run_s2_reused", "br1", 1, "dec_ok_1", json.dumps({"capability": "run-record-coverage@1", "inputs": ["art_z_coh"]}), "op1", "SUCCEEDED", "job_ok_1", "art_cov_out", "ek1"),
            )
            conn_ok.close()
            with closing(auditor_v2._open_ro(db_ok)) as ro_ok:
                rep_ok = auditor_v2.audit_run_supplemental(ro_ok, "run_s2_reused", v1_mod=auditor)
                self.assertEqual(rep_ok["tool_attempt_population"]["source_filter"], "GX")
                # Explicit recipe verified; surfaced automatic candidate NOT cross-credited!
                self.assertEqual(rep_ok["explicit_saved_or_imported_recipes"]["status"], "observed")
                self.assertTrue(rep_ok["explicit_saved_or_imported_recipes"]["exact_reuse_verified"])
                self.assertFalse(rep_ok["automatic_candidate_funnel"]["exact_reuse_verified"])
                self.assertEqual(rep_ok["automatic_candidate_funnel"]["outcome"], "surfaced_only")
                self.assertEqual(rep_ok["exact_reuse_chain"]["verified_chains"][0]["cited_output_refs"], ["art_cov_out"])

                # Counterfactual (b): Different parameter (publication_key vs committed entry_key) -> exact_reuse_verified=False!
                bad_param_inst = [{
                    "rowid": 1, "thread_id": "th_ok", "turn_id": "tu1", "call_id": "c_cf_param",
                    "tool": "gx_instantiate_recipe", "outcome": "SUCCESS", "reason": None, "field": None, "rejected_shape": None,
                    "accepted_arguments": inst_args,
                    "accepted_result": {
                        "recipe": "rec-cov@1", "digest": "f" * 64,
                        "ops": [{**inst_ops[0], "parameters": {"cohort_id": "publication_key"}}],
                    },
                }]
                ch_param = auditor_v2._verify_exact_reuse_chain(
                    ro_ok, "run_s2_reused", 1, bad_param_inst, auditor,
                    explicit_keys={("rec-cov@1", "f" * 64)}, surfaced_candidate_refs={"prior-workflow-candidate-demo@v-1"},
                )
                self.assertFalse(ch_param["exact_reuse_verified"])
                self.assertEqual(ch_param["unverified_or_rejected_proposals"][0]["reason"], "no_step_exact_committed_and_settled_match")

                # Counterfactual (c): preview_only=True with identical ops -> exact_reuse_verified=False!
                prev_inst = [{
                    "rowid": 2, "thread_id": "th_ok", "turn_id": "tu1", "call_id": "c_cf_prev",
                    "tool": "gx_instantiate_recipe", "outcome": "SUCCESS", "reason": None, "field": None, "rejected_shape": None,
                    "accepted_arguments": inst_args,
                    "accepted_result": {"recipe": "rec-cov@1", "digest": "f" * 64, "preview_only": True, "ops": inst_ops},
                }]
                ch_prev = auditor_v2._verify_exact_reuse_chain(
                    ro_ok, "run_s2_reused", 1, prev_inst, auditor,
                    explicit_keys={("rec-cov@1", "f" * 64)}, surfaced_candidate_refs={"prior-workflow-candidate-demo@v-1"},
                )
                self.assertFalse(ch_prev["exact_reuse_verified"])
                self.assertEqual(ch_prev["unverified_or_rejected_proposals"][0]["reason"], "preview_only")

                # Counterfactual (e): Automatic candidate exact reuse MUST NOT cross-credit unused explicit recipe!
                cand_inst = [{
                    "rowid": 3, "thread_id": "th_ok", "turn_id": "tu1", "call_id": "c_cf_cand",
                    "tool": "gx_instantiate_recipe", "outcome": "SUCCESS", "reason": None, "field": None, "rejected_shape": None,
                    "accepted_arguments": {**inst_args, "recipe": "prior-workflow-candidate-demo@v-1", "digest": "e" * 64},
                    "accepted_result": {"recipe": "prior-workflow-candidate-demo@v-1", "digest": "e" * 64, "ops": inst_ops},
                }]
                ch_cand = auditor_v2._verify_exact_reuse_chain(
                    ro_ok, "run_s2_reused", 1, cand_inst, auditor,
                    explicit_keys={("rec-cov@1", "f" * 64)}, surfaced_candidate_refs={"prior-workflow-candidate-demo@v-1"},
                )
                self.assertTrue(ch_cand["candidate_exact_reuse_verified"])
                self.assertFalse(ch_cand["explicit_exact_reuse_verified"])

            # Counterfactual (d): Intermediate-only citation (output cited in non-close dec_mid, NOT in close_run / v6.claim.adopted) -> False!
            db_mid = Path(td) / "case_v2_mid_only.db"
            conn_mid = _seed_base_db(db_mid, "run_s2_mid")
            conn_mid.execute(
                "INSERT INTO v6_saved_recipes(reference,digest,definition_json,source_run,sources_json) VALUES(?,?,?,?,?)",
                ("rec-cov@1", "f" * 64, json.dumps({"reference": "rec-cov@1", "title": "cov"}), "run_s1_src", "{}"),
            )
            conn_mid.execute(
                "INSERT INTO p0_roots(root_key,run_id,task_id,attempt,lease_id,thread_id,cwd,role,model,effort,brief,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("rk1", "run_s2_mid", "t1", 1, "l1", "th_mid", "/tmp", "planner", "m", "medium", "GX research brief\n{}", "IDLE"),
            )
            conn_mid.execute(
                "INSERT INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,outcome,diagnostic_json) VALUES(?,?,?,?,?,?,?,?)",
                ("run_s2_mid", "th_mid", "tu1", "c_inst_mid", "GX", "gx_instantiate_recipe", "SUCCESS", "{}"),
            )
            conn_mid.execute(
                "INSERT INTO p0_v6_native_calls(thread_id,call_id,turn_id,request_json) VALUES(?,?,?,?)",
                ("th_mid", "c_inst_mid", "tu1", json.dumps({"tool": "gx_instantiate_recipe", "arguments": inst_args})),
            )
            conn_mid.execute(
                "INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                ("th_mid", "c_inst_mid", "tu1", "0" * 64, json.dumps(inst_res)),
            )
            for tid, dref, dec_body, rcpt in (
                ("t1", "dec_m1", {"ops": inst_ops, "evidence_refs": ["art_z_coh"]}, {"aliases": {"local:p_cov": "node_m1"}}),
                ("t2", "dec_m2", {"ops": [], "evidence_refs": ["art_cov_out"], "rationale": "Intermediate step read art_cov_out"}, {}),
                ("t3", "dec_m3", {"ops": [{"op": "close_run"}], "evidence_refs": ["art_z_coh"], "rationale": "Closed without citing reused output"}, {}),
            ):
                conn_mid.execute(
                    "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                    (tid, "run_s2_mid", "run", f"ctx_{tid}", 1, "{}", '["art_z_coh","art_cov_out"]', f"ek_{tid}"),
                )
                conn_mid.execute(
                    "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (dref, "run_s2_mid", tid, f"ctx_{tid}", f"l_{tid}", "th_mid", f"tu_{tid}", f"c_{tid}", json.dumps({"decision": dec_body}), json.dumps(rcpt)),
                )
                conn_mid.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("run_s2_mid", "2026-12-18T00:00:05Z", "v6.decision.committed", "lead", "decision", dref, "EXECUTION_OBSERVED", "{}"),
                )
            conn_mid.execute(
                "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("node_m1", "run_s2_mid", "br1", 1, "dec_m1", json.dumps({"capability": "run-record-coverage@1", "inputs": ["art_z_coh"]}), "op1", "SUCCEEDED", "job_m1", "art_cov_out", "ek1"),
            )
            conn_mid.close()
            with closing(auditor_v2._open_ro(db_mid)) as ro_mid:
                rep_mid = auditor_v2.audit_run_supplemental(ro_mid, "run_s2_mid", v1_mod=auditor)
            self.assertFalse(rep_mid["exact_reuse_chain"]["exact_reuse_verified"])
            self.assertEqual(rep_mid["explicit_saved_or_imported_recipes"]["status"], "opportunity_missed")
            self.assertEqual(
                rep_mid["exact_reuse_chain"]["unverified_or_rejected_proposals"][0]["reason"],
                "not_cited_in_close_run_or_adopted_claim",
            )

            # Counterfactual (f) (Codex R03 §1-2): Same committed decision holds BOTH record-level chain
            # (node_entry_spec -> node_entry_res -> art_entry_out) and publication-level chain
            # (node_pub_spec -> node_pub_res -> art_pub_out); close_run cites ONLY art_entry_out!
            # Mutating step-1 params to publication_key while keeping local:pmid_entry_spec name MUST NOT
            # splice node_pub_spec with node_entry_res (and MUST be rejected when only art_entry_out is cited)!
            db_dual = Path(td) / "case_v2_dual_branch.db"
            conn_dual = _seed_base_db(db_dual, "run_s2_dual")
            conn_dual.execute(
                "INSERT INTO v6_saved_recipes(reference,digest,definition_json,source_run,sources_json) VALUES(?,?,?,?,?)",
                ("rec-dual@1", "d" * 64, json.dumps({"reference": "rec-dual@1", "title": "dual"}), "run_s1_src", "{}"),
            )
            op_e_spec = {"op": "add_node", "node": "local:pmid_entry_spec", "branch": "local:b", "capability": "derive-record-coverage@2", "inputs": ["art_src"], "parameters": {"cohort_id": "entry_key", "evidence_id": "entry_key"}}
            op_p_spec = {"op": "add_node", "node": "local:pmid_pub_spec", "branch": "local:b", "capability": "derive-record-coverage@2", "inputs": ["art_src"], "parameters": {"cohort_id": "publication_key", "evidence_id": "publication_key"}}
            op_e_run = {"op": "add_node", "node": "local:external_entry", "branch": "local:b", "capability": "run-record-coverage@1", "depends_on": ["local:pmid_entry_spec"], "inputs": ["art_z", "art_z", "local:pmid_entry_spec"], "parameters": {}}
            op_p_run = {"op": "add_node", "node": "local:external_pub", "branch": "local:b", "capability": "run-record-coverage@1", "depends_on": ["local:pmid_pub_spec"], "inputs": ["art_z", "art_z", "local:pmid_pub_spec"], "parameters": {}}
            dual_aliases = {
                "local:pmid_entry_spec": "node_entry_spec",
                "local:pmid_pub_spec": "node_pub_spec",
                "local:external_entry": "node_entry_res",
                "local:external_pub": "node_pub_res",
            }
            for tid, dref, dec_body, rcpt in (
                ("t1", "dec_dual_1", {"ops": [op_e_spec, op_p_spec, op_e_run, op_p_run], "evidence_refs": ["art_src", "art_z"]}, {"aliases": dual_aliases}),
                ("t2", "dec_dual_2", {"ops": [{"op": "close_run"}], "evidence_refs": ["art_entry_out"], "rationale": "Record-level 95/120 only"}, {}),
            ):
                conn_dual.execute(
                    "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                    (tid, "run_s2_dual", "run", f"ctx_{tid}", 1, "{}", '["art_src","art_z","art_entry_out","art_pub_out"]', f"ek_{tid}"),
                )
                conn_dual.execute(
                    "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (dref, "run_s2_dual", tid, f"ctx_{tid}", f"l_{tid}", "th_d", f"tu_{tid}", f"c_{tid}", json.dumps({"decision": dec_body}), json.dumps(rcpt)),
                )
                conn_dual.execute(
                    "INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,evidence_level,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("run_s2_dual", "2026-12-18T00:00:05Z", "v6.decision.committed", "lead", "decision", dref, "EXECUTION_OBSERVED", "{}"),
                )
            for nid, cap, ins, rref in (
                ("node_entry_spec", "derive-record-coverage@2", ["art_src"], "art_e_spec"),
                ("node_pub_spec", "derive-record-coverage@2", ["art_src"], "art_p_spec"),
                ("node_entry_res", "run-record-coverage@1", ["art_z", "art_z", "node_entry_spec"], "art_entry_out"),
                ("node_pub_res", "run-record-coverage@1", ["art_z", "art_z", "node_pub_spec"], "art_pub_out"),
            ):
                conn_dual.execute(
                    "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (nid, "run_s2_dual", "br1", 1, "dec_dual_1", json.dumps({"capability": cap, "inputs": ins}), f"op_{nid}", "SUCCEEDED", f"job_{nid}", rref, f"ek_{nid}"),
                )
            conn_dual.close()

            def _mk_dual_inst(cid, ops_list):
                return [{
                    "rowid": 1, "thread_id": "th_d", "turn_id": "tu_t1", "call_id": cid,
                    "tool": "gx_instantiate_recipe", "outcome": "SUCCESS", "reason": None, "field": None, "rejected_shape": None,
                    "accepted_arguments": {"recipe": "rec-dual@1", "digest": "d" * 64, "inputs": {"source": "art_src", "cohort": "art_z"}},
                    "accepted_result": {"recipe": "rec-dual@1", "digest": "d" * 64, "ops": ops_list},
                }]

            spliced_step1 = {**op_e_spec, "parameters": {"cohort_id": "publication_key", "evidence_id": "publication_key"}}
            with closing(auditor_v2._open_ro(db_dual)) as ro_dual:
                # 1) True record chain passes and cites art_entry_out
                ch_rec = auditor_v2._verify_exact_reuse_chain(
                    ro_dual, "run_s2_dual", 1, _mk_dual_inst("c_rec", [op_e_spec, op_e_run]), auditor,
                    explicit_keys={("rec-dual@1", "d" * 64)}, surfaced_candidate_refs=set(),
                )
                self.assertTrue(ch_rec["exact_reuse_verified"])
                self.assertEqual(ch_rec["verified_chains"][0]["settled_node_ids"], ["node_entry_spec", "node_entry_res"])
                self.assertEqual(ch_rec["verified_chains"][0]["cited_output_refs"], ["art_entry_out"])

                # 2) True publication chain rejected because close_run only cites art_entry_out (NOT art_pub_out)
                ch_pub = auditor_v2._verify_exact_reuse_chain(
                    ro_dual, "run_s2_dual", 1, _mk_dual_inst("c_pub", [op_p_spec, op_p_run]), auditor,
                    explicit_keys={("rec-dual@1", "d" * 64)}, surfaced_candidate_refs=set(),
                )
                self.assertFalse(ch_pub["exact_reuse_verified"])
                self.assertEqual(ch_pub["unverified_or_rejected_proposals"][0]["reason"], "not_cited_in_close_run_or_adopted_claim")

                # 3) Codex R03 spliced proposal (local:pmid_entry_spec mutated to publication_key + local:external_entry):
                #    resolves to true pub chain (node_pub_spec -> node_pub_res), NEVER splices with node_entry_res -> REJECTED!
                ch_splice = auditor_v2._verify_exact_reuse_chain(
                    ro_dual, "run_s2_dual", 1, _mk_dual_inst("c_splice", [spliced_step1, op_e_run]), auditor,
                    explicit_keys={("rec-dual@1", "d" * 64)}, surfaced_candidate_refs=set(),
                )
                self.assertFalse(ch_splice["exact_reuse_verified"])
                self.assertEqual(ch_splice["unverified_or_rejected_proposals"][0]["settled_node_ids"], ["node_pub_spec", "node_pub_res"])
                self.assertEqual(ch_splice["unverified_or_rejected_proposals"][0]["reason"], "not_cited_in_close_run_or_adopted_claim")


if __name__ == "__main__":
    unittest.main()
