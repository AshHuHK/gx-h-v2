"""Step 0 same-harness closed-state falsification + Batch 1 (A0 + A1 + C + B1) acceptance tests.

Pins the closed baseline strictly via ``git archive 9baf8ce17569c63304b74f52f62c753ff6bf158c``
(never reading any mutable production checkout) and executes identical probes in isolated subprocesses
against BOTH the frozen ``9baf8ce1`` baseline (must reproduce every bug) and the Batch 1 candidate (must pass).
"""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import shipped
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    harness_policy,
    python_transform,
    recipe_archive,
    root_delivery,
    roots as p0_roots,
    v62_lead,
    v62_native,
    v6_decisions,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store
from gx_core.plugins import cli as plugin_cli
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch_op


BASELINE_COMMIT = "9baf8ce17569c63304b74f52f62c753ff6bf158c"
HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent


# Frozen 36-pair (source_module, target_module) full-AST baseline for adapters.* / gx_struct_math / gx_bio_entity
# inside gx-h/gx_core/ across all scopes (module body, try blocks, function bodies).
FROZEN_36_CORE_PAIRS = frozenset({
    ("jobs/diagnostics.py", "adapters.scientific"),
    ("p0/acquired_material.py", "adapters.scientific"),
    ("p0/candidate_cohort.py", "adapters.scientific.cohort_identity"),
    ("p0/candidate_cohort.py", "adapters.scientific.cohort_records"),
    ("p0/catalog_index.py", "adapters.scientific.legacy_slot_contracts"),
    ("p0/compute.py", "adapters.local.artifact_analysis.worker"),
    ("p0/consensus_inputs.py", "adapters.scientific.consensus_reader"),
    ("p0/consensus_inputs.py", "adapters.scientific.method_contracts"),
    ("p0/consumption_gate.py", "adapters.scientific.legacy_handoff"),
    ("p0/consumption_gate.py", "adapters.scientific.method_contracts"),
    ("p0/consumption_gate.py", "gx_struct_math"),
    ("p0/design_charter.py", "adapters.scientific.condition_fields"),
    ("p0/design_charter.py", "gx_struct_math"),
    ("p0/enzyme_report_projection.py", "adapters.scientific"),
    ("p0/evidence_audit_closeout.py", "adapters.scientific"),
    ("p0/evidence_audit_closeout.py", "adapters.scientific.method_contracts"),
    ("p0/evidence_audit_closeout.py", "adapters.scientific.molecular_cohorts"),
    ("p0/evidence_audit_closeout.py", "gx_struct_math"),
    ("p0/macrocycle_assessment.py", "adapters.scientific.method_contracts"),
    ("p0/molecule_adjudication.py", "adapters.scientific.cohort_identity"),
    ("p0/python_transform.py", "gx_struct_math"),
    ("p0/research_closeout.py", "adapters.scientific.publication_coverage"),
    ("p0/research_report.py", "adapters.scientific"),
    ("p0/research_report_facts.py", "adapters.scientific.publication_coverage"),
    ("p0/sci_verification.py", "adapters.scientific.method_contracts"),
    ("p0/sci_verification.py", "gx_struct_math"),
    ("p0/sci_verification.py", "gx_struct_math.parser"),
    ("p0/v621_metrics.py", "adapters.scientific.method_contracts"),
    ("p0/v622_sources.py", "adapters.scientific"),
    ("p0/v62_outputs.py", "adapters.scientific.method_contracts"),
    ("p0/v62_outputs.py", "gx_struct_math.conformer"),
    ("p0/v62_sources.py", "adapters.scientific"),
    ("p0/v62_sources.py", "adapters.scientific.method_contracts"),
    ("p0/v6_jobs.py", "adapters.scientific"),
    ("p0/v6_jobs.py", "adapters.scientific.method_contracts"),
    ("plugins/goal.py", "adapters.scientific.method_contracts"),
})

# Frozen known domain-literal conditional expressions baseline in gx-h/gx_core/.
# Honest scope: covers known domain identifiers only; does not claim to detect arbitrary unknown domain strings.
KNOWN_DOMAIN_LITERALS = (
    "gx_struct_math",
    "gx_bio_entity",
    "bio-structure",
    "macrocycle",
    "cyclic_peptide",
    "protein_design",
    "boltz2",
    "alphafold",
    "protenix",
    "rfd4",
    "rfpeptides",
    "theophylline",
    "gabarap",
)

FROZEN_8_COND_LITERALS = frozenset({
    ("p0/catalog_taxonomy.py", "protenix"),
    ("p0/catalog_taxonomy.py", "rfd4"),
    ("p0/catalog_taxonomy.py", "rfpeptides"),
    ("p0/handoff_adapters.py", "macrocycle"),
    ("p0/handoff_adapters.py", "rfd4"),
    ("p0/molecule_adjudication.py", "macrocycle"),
    ("p0/python_transform.py", "gx_struct_math"),
    ("p0/seat_routing.py", "macrocycle"),
})


def _write_grid_input(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "fixture_version": "1",
                "synthetic": True,
                "method_id": "fixture-grid",
                "method_version": "1",
                "candidates": [{"candidate_id": "c1", "x": 1}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _extract_baseline_product(dest: Path) -> Path:
    """Extract a self-contained frozen 9baf8ce1 product root (gx_core + bin + acceptance *.py helpers)."""
    acc_py = [
        ln.strip()
        for ln in subprocess.check_output(
            ["git", "ls-tree", "-r", "--name-only", BASELINE_COMMIT, "acceptance"],
            cwd=str(REPO_ROOT),
            text=True,
        ).splitlines()
        if ln.strip().endswith(".py")
    ]
    tar_bytes = subprocess.check_output(
        ["git", "archive", "--format=tar", BASELINE_COMMIT, "gx-h/gx_core", "bin", *acc_py],
        cwd=str(REPO_ROOT),
    )
    tar_path = dest / "baseline.tar"
    tar_path.write_bytes(tar_bytes)
    with tarfile.open(tar_path, "r") as tf:
        tf.extractall(dest)
    tar_path.unlink()
    base_harness = dest / "gx-h"
    import shutil
    for child in HARNESS_ROOT.iterdir():
        if child.name == "gx_core" or child.name.startswith("."):
            continue
        target = base_harness / child.name
        if not target.exists():
            if child.is_dir() and child.name in ("plugins", "config", "contracts", "capabilities"):
                shutil.copytree(child, target, copy_function=os.link)
            else:
                target.symlink_to(child)
    if (REPO_ROOT / "vendor").exists() and not (dest / "vendor").exists():
        shutil.copytree(REPO_ROOT / "vendor", dest / "vendor", copy_function=os.link)
    return dest


def _run_probe(product_dir: Path, code: str, *, extra_env: dict[str, str] | None = None) -> dict:
    """Run an identical self-contained JSON probe against either frozen baseline or Batch 1 candidate."""
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{product_dir / 'gx-h'}:{product_dir}"
    env["GX_CODEX_OFFLINE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GX_EXPECTED_PRODUCT_ROOT"] = str(product_dir.resolve())
    if extra_env:
        env.update(extra_env)
    prologue = textwrap.dedent("""
        import os
        from pathlib import Path
        import gx_core
        _exp = Path(os.environ["GX_EXPECTED_PRODUCT_ROOT"]).resolve()
        _act = Path(gx_core.__file__).resolve()
        assert _act.is_relative_to(_exp), f"gx_core leaked outside {_exp}: {_act}"
    """)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", prologue + "\n" + textwrap.dedent(code)],
        cwd=str(product_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Probe failed (rc={proc.returncode}, product={product_dir}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def _clone_closed_run_as_sibling(
    conn: sqlite3.Connection,
    *,
    src_run_id: str,
    new_run_id: str,
    project_ref: str,
    step_param_tag: str | None = None,
    close_after_event: bool = False,
) -> int:
    """Clone an authentic settled+closed Run in SQLite with distinct run_id, node_ids, job_ids, and params."""
    src_run = dict(conn.execute("SELECT * FROM runs WHERE run_id=?", (src_run_id,)).fetchone())
    src_goal = dict(conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (src_run_id,)).fetchone())
    src_branches = [dict(r) for r in conn.execute("SELECT * FROM v6_branches WHERE run_id=?", (src_run_id,)).fetchall()]
    src_gvs = [dict(r) for r in conn.execute("SELECT * FROM v6_graph_versions WHERE run_id=? ORDER BY version ASC", (src_run_id,)).fetchall()]
    src_nodes = [dict(r) for r in conn.execute("SELECT * FROM v6_nodes WHERE run_id=? ORDER BY rowid ASC", (src_run_id,)).fetchall()]
    src_jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE run_id=? ORDER BY rowid ASC", (src_run_id,)).fetchall()]
    src_arts = [dict(r) for r in conn.execute("SELECT * FROM artifacts WHERE run_id=? ORDER BY rowid ASC", (src_run_id,)).fetchall()]
    src_manifests = [
        dict(r) for r in conn.execute(
            "SELECT * FROM p0_execution_manifests WHERE job_id IN (SELECT job_id FROM jobs WHERE run_id=?) ORDER BY rowid ASC",
            (src_run_id,),
        ).fetchall()
    ]
    src_attempts = [dict(r) for r in conn.execute("SELECT * FROM v6_job_attempts WHERE run_id=? ORDER BY rowid ASC", (src_run_id,)).fetchall()]

    sfx = hashlib.sha256(f"{new_run_id}:{step_param_tag}".encode()).hexdigest()[:12]
    art_map = {a["artifact_ref"]: f"gxa_{sfx}_{i}" for i, a in enumerate(src_arts)}
    ns_map = {a["namespace"]: f"{new_run_id}/{sfx}/{a['namespace']}" for a in src_arts if a.get("namespace")}
    branch_map = {b["branch_id"]: f"br_{sfx}_{i}" for i, b in enumerate(src_branches)}
    node_map = {n["node_id"]: f"nd_{sfx}_{i}" for i, n in enumerate(src_nodes)}
    job_map = {j["job_id"]: f"jb_{sfx}_{i}" for i, j in enumerate(src_jobs)}

    def _remap_str(val: str | None) -> str | None:
        if not isinstance(val, str):
            return val
        out = val
        # Remap longest namespaces/ids first before raw run_id substitution
        for m in (ns_map, art_map, branch_map, node_map, job_map):
            for k in sorted(m, key=len, reverse=True):
                if k in out:
                    out = out.replace(k, m[k])
        return out.replace(src_run_id, new_run_id)

    def _insert(table: str, row: dict):
        cols = list(row.keys())
        conn.execute(
            f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
            [row[c] for c in cols],
        )

    # 1) runs
    run_row = dict(src_run)
    run_row["run_id"] = new_run_id
    run_row["project_ref"] = project_ref
    run_row["inputs_json"] = _remap_str(run_row["inputs_json"])
    if run_row.get("budget_ref"):
        run_row["budget_ref"] = None
    _insert("runs", run_row)

    # 2) artifacts
    svc = ArtifactService(conn)
    cloned_arts = []
    for a in src_arts:
        ar = dict(a)
        ar["run_id"] = new_run_id
        ar["artifact_ref"] = art_map[a["artifact_ref"]]
        for col in ("path_id", "task_id", "lease_ref"):
            if col in ar:
                ar[col] = None
        if ar.get("job_id") in job_map:
            ar["job_id"] = job_map[ar["job_id"]]
        if ar.get("producer_job_id") in job_map:
            ar["producer_job_id"] = job_map[ar["producer_job_id"]]
        if ar.get("namespace"):
            old_ns = ar["namespace"]
            ar["namespace"] = ns_map[old_ns]
            src_file = svc.resolve_path(old_ns, ar["rel_path"])
            dst_file = svc.resolve_path(ar["namespace"], ar["rel_path"])
            if src_file.is_file() and not dst_file.exists():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                os.link(src_file, dst_file)
        if ar.get("metadata_json"):
            ar["metadata_json"] = _remap_str(ar["metadata_json"])
        _insert("artifacts", ar)
        cloned_arts.append(ar)

    # 3) v6_goals / v6_graph_versions / v6_branches / jobs / v6_nodes
    goal_row = dict(src_goal)
    goal_row["run_id"] = new_run_id
    goal_row["status"] = "CLOSED"
    goal_row["materials_json"] = _remap_str(goal_row["materials_json"])
    if goal_row.get("stop_decision_ref") in art_map:
        goal_row["stop_decision_ref"] = art_map[goal_row["stop_decision_ref"]]
    _insert("v6_goals", goal_row)

    for gv in src_gvs:
        gvr = dict(gv)
        gvr["run_id"] = new_run_id
        gvr["graph_json"] = _remap_str(gvr["graph_json"])
        if gvr.get("decision_ref") in art_map:
            gvr["decision_ref"] = art_map[gvr["decision_ref"]]
        _insert("v6_graph_versions", gvr)

    for b in src_branches:
        br = dict(b)
        br["branch_id"] = branch_map[b["branch_id"]]
        br["run_id"] = new_run_id
        if br.get("decision_ref") in art_map:
            br["decision_ref"] = art_map[br["decision_ref"]]
        if br.get("stop_decision_ref") in art_map:
            br["stop_decision_ref"] = art_map[br["stop_decision_ref"]]
        br["spec_json"] = _remap_str(br["spec_json"])
        _insert("v6_branches", br)

    for j in src_jobs:
        jr = dict(j)
        jr["job_id"] = job_map[j["job_id"]]
        jr["run_id"] = new_run_id
        for col in ("path_id", "task_id", "lease_ref", "reservation_ref"):
            if col in jr:
                jr[col] = None
        jr["idempotency_key"] = f"{jr['idempotency_key']}:{sfx}"
        jr["submit_intent_json"] = _remap_str(jr["submit_intent_json"])
        for col in ("manifest_ref", "input_manifest_ref", "result_ref", "verification_ref"):
            if jr.get(col) in art_map:
                jr[col] = art_map[jr[col]]
        if jr.get("result_json"):
            jr["result_json"] = _remap_str(jr["result_json"])
        _insert("jobs", jr)

    for n in src_nodes:
        nr = dict(n)
        nr["node_id"] = node_map[n["node_id"]]
        nr["run_id"] = new_run_id
        nr["branch_id"] = branch_map[n["branch_id"]]
        if nr.get("decision_ref") in art_map:
            nr["decision_ref"] = art_map[nr["decision_ref"]]
        if nr.get("job_id") in job_map:
            nr["job_id"] = job_map[nr["job_id"]]
        if nr.get("result_ref") in art_map:
            nr["result_ref"] = art_map[nr["result_ref"]]
        nr["operation_key"] = f"{nr['operation_key']}:{sfx}"
        sp = json.loads(_remap_str(nr["spec_json"]))
        if step_param_tag is not None:
            sp["parameters"] = {**(sp.get("parameters") or {}), "clone_tag": step_param_tag}
        nr["spec_json"] = json.dumps(sp, separators=(",", ":"))
        _insert("v6_nodes", nr)

    node_exec_key_map: dict[str, str] = {}
    for att in src_attempts:
        ar2 = dict(att)
        ar2["node_id"] = node_map[att["node_id"]]
        ar2["run_id"] = new_run_id
        ar2["operation_key"] = f"{att['operation_key']}:{sfx}"
        id_doc = json.loads(_remap_str(att["identity_json"]))
        if isinstance(id_doc, dict) and step_param_tag is not None:
            id_doc["parameters"] = {**(id_doc.get("parameters") or {}), "clone_tag": step_param_tag}
        ar2["identity_json"] = ids.canonical_json(id_doc)
        ar2["exec_key"] = ids.sha256_of_obj(id_doc)
        node_exec_key_map[ar2["node_id"]] = ar2["exec_key"]
        req_doc = json.loads(_remap_str(att["request_json"]))
        if isinstance(req_doc, dict) and step_param_tag is not None:
            req_doc["parameters"] = {**(req_doc.get("parameters") or {}), "clone_tag": step_param_tag}
        ar2["request_json"] = ids.canonical_json(req_doc)
        ar2["request_sha256"] = ids.sha256_of_obj(req_doc)
        if ar2.get("reused_from") in node_map:
            ar2["reused_from"] = node_map[ar2["reused_from"]]
        _insert("v6_job_attempts", ar2)
        conn.execute("UPDATE v6_nodes SET exec_key=? WHERE node_id=?", (ar2["exec_key"], ar2["node_id"]))

    for m in src_manifests:
        mr = dict(m)
        mr["job_id"] = job_map[m["job_id"]]
        adm = json.loads(_remap_str(mr["admission_json"]))
        adm["job_id"] = mr["job_id"]
        adm["run_id"] = new_run_id
        if step_param_tag is not None:
            adm["parameters"] = {**(adm.get("parameters") or {}), "clone_tag": step_param_tag}
        owner = adm.get("owner")
        if isinstance(owner, dict) and owner.get("node_id") in node_exec_key_map:
            owner["exec_key"] = node_exec_key_map[owner["node_id"]]
        adm_sha = ids.sha256_of_obj(adm)
        mr["admission_json"] = ids.canonical_json(adm)
        mr["admission_sha256"] = adm_sha
        if mr.get("completion_json"):
            comp = json.loads(_remap_str(mr["completion_json"]))
            comp["job_id"] = mr["job_id"]
            comp["run_id"] = new_run_id
            comp["admission_sha256"] = adm_sha
            mr["completion_json"] = ids.canonical_json(comp)
            mr["completion_sha256"] = ids.sha256_of_obj(comp)
        _insert("p0_execution_manifests", mr)

    # 5) Publish events for cloned outputs (exact 7-field publication provenance!) + close event
    for ar in cloned_arts:
        new_ref = ar["artifact_ref"]
        store.append_event(
            conn, run_id=new_run_id, kind="artifact.published", actor="test",
            subject_kind="artifact", subject_id=new_ref,
            payload={
                "artifact_ref": new_ref,
                "sha256": ar["sha256"],
                "kind": ar["kind"],
                "origin": ar["origin"],
                "bytes": ar["bytes"],
                "task_id": ar.get("task_id"),
                "media_type": ar.get("media_type"),
                "rel_path": ar.get("rel_path"),
            },
        )
    return store.append_event(
        conn, run_id=new_run_id, kind="v6.goal.closed", actor="test",
        subject_kind="run", subject_id=new_run_id, payload={"goal_version": 1, "clone_tag": step_param_tag},
    )


class Step10Batch1AcceptanceTests(unittest.TestCase):
    _baseline_tmp: tempfile.TemporaryDirectory
    _baseline_product: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._baseline_tmp = tempfile.TemporaryDirectory(prefix=".gx_step0_baseline_", dir=str(REPO_ROOT.parent))
        cls._baseline_product = _extract_baseline_product(Path(cls._baseline_tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._baseline_tmp.cleanup()

    # ------------------------------------------------------------------ A0 (L1)
    def test_01_a0_tool_schema_invariance_folded_survey_recovery_and_shared_budget(self):
        """L1 / A0: same-harness falsification vs 9baf8ce1 for tool/schema invariance, folded survey recovery, aliasing, and shared budget."""
        probe = r"""
        import json, tempfile
        from copy import deepcopy
        from pathlib import Path
        from acceptance.harness_refactor.modules.research_study import ResearchStudy
        from gx_core.capabilities import shipped
        from gx_core.p0 import harness_policy, roots as p0_roots, v62_lead, v62_native, v6_native

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "a0"
            grid = Path(td) / "grid.json"
            grid.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True,
                "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "c1", "x": 1}],
            }), encoding="utf-8")
            pin_digest = shipped.pin(shipped.GRID)
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                full_brief = deepcopy(s.brief(s.lead))

                # 1) Deliver short-packet aliasing check
                short_brief = {"run_id": s.run_id, "scope": "run", "goal": "short", "capability_summary": {"scope": "run", "entries": {}}}
                out_full, out_pkt = v62_lead.deliver(s.conn, short_brief, 65536)
                out_pkt["mutated_marker"] = True
                deliver_aliased = "mutated_marker" in out_full

                # 2) Module catalog cleared while keeping real availability signal
                full_specs = v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=full_brief, conn=s.conn, run_id=s.run_id)
                mod_cleared = deepcopy(full_brief)
                mod_cleared.pop("module_catalog", None)
                cleared_mod_specs = v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=mod_cleared, conn=s.conn, run_id=s.run_id)

                # 3) catalog_discovery omitted/emptied (folded under budget)
                disc_folded = deepcopy(full_brief)
                disc_folded.pop("catalog_discovery", None)
                folded_disc_specs = v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=disc_folded, conn=s.conn, run_id=s.run_id)

                q_full = next(t for t in full_specs if t["name"] == v62_native.QUERY)
                q_folded = next((t for t in folded_disc_specs if t["name"] == v62_native.QUERY), None)

                # 4) Folded packet live gx_query_catalog survey receipt + subsequent gx_decide_revision!
                # Reset any prior survey event opened by SurveyedStudy so we test recovery from a cold folded brief.
                s.conn.execute("DELETE FROM events WHERE run_id=? AND kind='research.catalog.surveyed'", (s.run_id,))
                folded_live = deepcopy(full_brief)
                folded_live.pop("catalog_discovery", None)
                folded_live["full_brief_ref"] = "gxa_folded_stub"
                s.conn.execute(
                    "UPDATE p0_roots SET brief=? WHERE thread_id=?",
                    (v6_native.PREFIX + json.dumps(folded_live, separators=(",", ":")), s.lead.thread),
                )
                s.conn.commit()
                folded_query_ok = False
                folded_query_err = None
                try:
                    s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-folded-survey")
                    folded_query_ok = True
                except Exception as exc:
                    folded_query_err = type(exc).__name__ + ":" + str(exc)
                surveyed_cnt = s.conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind='research.catalog.surveyed'",
                    (s.run_id,),
                ).fetchone()[0]

                decide_ok = False
                decide_err = None
                try:
                    s.call(
                        s.lead,
                        v6_native.DECIDE,
                        {
                            "decision": {
                                "rationale": "Proceed after folded catalog survey.",
                                "evidence_refs": [s.materials[0]],
                                "ops": [
                                    {
                                        "op": "add_node",
                                        "capability": shipped.GRID,
                                        "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                        "parameters": {"operation": "direct"},
                                        "question": "Check folded survey recovery",
                                    },
                                ],
                            }
                        },
                        "dec-after-folded-survey",
                    )
                    decide_ok = True
                except Exception as exc:
                    decide_err = getattr(exc, "details", {}).get("reason") or type(exc).__name__ + ":" + str(exc)

                print(json.dumps({
                    "deliver_aliased": deliver_aliased,
                    "has_mod_avail_flag": bool(full_brief.get("module_catalog_available")),
                    "has_disc_avail_flag": bool(full_brief.get("catalog_discovery_available")),
                    "full_tool_names": sorted(t["name"] for t in full_specs),
                    "cleared_mod_tool_names": sorted(t["name"] for t in cleared_mod_specs),
                    "mod_schema_equal": full_specs == cleared_mod_specs,
                    "folded_disc_tool_names": sorted(t["name"] for t in folded_disc_specs),
                    "q_full_props": sorted(q_full["inputSchema"]["properties"].keys()),
                    "q_folded_props": sorted(q_folded["inputSchema"]["properties"].keys()) if q_folded else [],
                    "disc_schema_equal": full_specs == folded_disc_specs,
                    "folded_query_ok": folded_query_ok,
                    "folded_query_err": folded_query_err,
                    "surveyed_cnt": surveyed_cnt,
                    "decide_ok": decide_ok,
                    "decide_err": decide_err,
                }))
        """
        base = _run_probe(self._baseline_product, probe)
        cand = _run_probe(REPO_ROOT, probe)

        # Closed state (9baf8ce1) MUST reproduce the exact bugs:
        self.assertTrue(base["deliver_aliased"], f"9baf8ce1 should reproduce deliver() aliasing: {base}")
        self.assertFalse(base["has_mod_avail_flag"], f"9baf8ce1 lacked module_catalog_available in list mode: {base}")
        self.assertNotIn("gx_open_module", base["cleared_mod_tool_names"], f"9baf8ce1 dropped gx_open_module: {base}")
        self.assertFalse(base["folded_query_ok"], f"9baf8ce1 broke gx_query_catalog(kind='all') after folding catalog_discovery: {base}")
        self.assertEqual(base["surveyed_cnt"], 0, f"9baf8ce1 skipped catalog survey receipt on folded brief: {base}")

        # Open state (Batch 1) MUST pass 100% invariance & recovery:
        self.assertFalse(cand["deliver_aliased"])
        self.assertTrue(cand["has_mod_avail_flag"])
        self.assertTrue(cand["has_disc_avail_flag"])
        self.assertEqual(cand["full_tool_names"], cand["cleared_mod_tool_names"])
        self.assertTrue(cand["mod_schema_equal"])
        self.assertIn("gx_open_module", cand["cleared_mod_tool_names"])
        self.assertIn("gx_cancel_module", cand["cleared_mod_tool_names"])
        self.assertIn("gx_reply_module", cand["cleared_mod_tool_names"])
        self.assertEqual(cand["full_tool_names"], cand["folded_disc_tool_names"])
        self.assertEqual(cand["q_full_props"], cand["q_folded_props"])
        for req_filter in ("provider", "required_outputs", "view", "plugin_category", "object_tag", "taxonomy_domain", "taxonomy_activity", "taxonomy_task"):
            self.assertIn(req_filter, cand["q_folded_props"])
            self.assertNotIn(req_filter, base["q_folded_props"], f"9baf8ce1 should have stripped {req_filter}: {base}")
        self.assertTrue(cand["disc_schema_equal"])
        self.assertTrue(cand["folded_query_ok"], f"Batch 1 folded query must succeed: {cand}")
        self.assertGreaterEqual(cand["surveyed_cnt"], 1)
        self.assertTrue(cand["decide_ok"], f"Batch 1 folded survey recovery should allow decide: {cand}")

        # Shared UTF-8 budget metering + priority-squeeze progression (full_cards -> entry_only -> omitted)
        with tempfile.TemporaryDirectory() as td_sq:
            work_sq = Path(td_sq) / "sq"
            grid_sq = _write_grid_input(Path(td_sq) / "grid.json")
            with ResearchStudy(
                work_sq,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid_sq), "role": "grid"}],
                },
            ) as s_sq:
                real_brief = deepcopy(s_sq.brief(s_sq.lead))
                real_brief["capability_summary"] = {
                    "scope": "run",
                    "counts": {"installed": 10, "discoverable": 12, "authorized": 4, "dependency_ready": 4},
                    "top_ready_methods": [
                        {"ref": f"demo-method-{i}@1", "cost": "local_cpu", "in": ["grid"], "entry": "add_node"}
                        for i in range(6)
                    ],
                    "top_skills": [{"ref": "demo-skill@1", "use": "knowledge_only", "entry": "gx_query_catalog"}],
                    "compatible_recipes": [],
                    "entries": {"compute": "add_node", "details_and_playbooks": "gx_query_catalog", "recipes": "read_only"},
                    "folding_non_blocking": True,
                }
                _, pkt_full = v62_lead.deliver(s_sq.conn, deepcopy(real_brief), 65536)
                m_full = v62_lead.measure_discovery_budget(pkt_full)
                self.assertEqual(m_full["fold_state"], "full_cards")
                self.assertEqual(len(m_full["delivered_method_refs"]), 6)
                self.assertEqual(m_full["delivered_actions"]["demo-method-0@1"], "add_node")
                m_text = v62_lead.measure_delivery_text(v6_native.PREFIX + json.dumps(pkt_full, separators=(",", ":")))
                self.assertEqual(m_text["combined_bytes"], m_full["combined_bytes"])
                self.assertEqual(m_text["fold_state"], "full_cards")

                # Add priority-0 counterevidence + long observations so tightening limit smoothly squeezes
                # capability_summary from full_cards -> entry_only -> omitted while preserving availability flags!
                squeezed = deepcopy(real_brief)
                squeezed["decision_delta"] = {
                    "since_cursor": 0,
                    "through_cursor": squeezed.get("snapshot_head_seq") or 5,
                    "goal_version": 1,
                    "changed_items": [{"priority": 0, "kind": "counterevidence", "reason": "Adverse finding " + ("X" * 180)}],
                    "generative_offers": [],
                    "summary": {"priority_zero_count": 1},
                }
                squeezed["observations"] = [{"text": "Obs " + ("Y" * 400), "ref": s_sq.materials[0]} for _ in range(12)]
                seen_states = set()
                full_sz = v62_lead._size(squeezed)
                # Probe a grid of limits from tight (< header + entry_only) up through roomy
                base_hdr_sz = v62_lead._size(
                    v62_lead.deliver(s_sq.conn, deepcopy(squeezed), 2048)[1]
                )
                for delta in (0, 200, 400, 600, 900, 1300, 1800, 2500, 4000, full_sz + 512):
                    lim = base_hdr_sz + len(v6_native.PREFIX.encode("utf-8")) + delta
                    with store.transaction(s_sq.conn):
                        _, pkt_s = v62_lead.deliver(s_sq.conn, deepcopy(squeezed), lim)
                    st = v62_lead.measure_discovery_budget(pkt_s)["fold_state"]
                    seen_states.add(st)
                    self.assertTrue(pkt_s.get("module_catalog_available"))
                    self.assertTrue(pkt_s.get("catalog_discovery_available"))
                self.assertIn("full_cards", seen_states, f"Expected full_cards, saw {seen_states}")
                self.assertIn("entry_only", seen_states, f"Expected entry_only under squeeze, saw {seen_states}")
                self.assertIn("omitted", seen_states, f"Expected omitted under squeeze, saw {seen_states}")

                # Codex §2/§5: module_catalog uses `version` (not only `module_version`), so m@3 never becomes m!
                m_mod = v62_lead.measure_discovery_budget({"module_catalog": [{"module_id": "m", "version": "3"}]})
                self.assertEqual(m_mod["delivered_module_refs"], ["m@3"])

                # Codex §5 T01: real filtered gx_query_catalog parity between unfolded vs folded brief!
                unfolded_filt = s_sq.call(
                    s_sq.lead, v62_native.QUERY,
                    {"kind": "method", "query": "fixture-grid", "limit": 10},
                    "q-filt-unfolded",
                )
                folded_row = deepcopy(s_sq.brief(s_sq.lead))
                folded_row.pop("catalog_discovery", None)
                folded_row["materials"] = []
                folded_row["nodes"] = []
                folded_row["full_brief_ref"] = "gxa_folded_filt_stub"
                s_sq.conn.execute(
                    "UPDATE p0_roots SET brief=? WHERE thread_id=?",
                    (v6_native.PREFIX + json.dumps(folded_row, separators=(",", ":")), s_sq.lead.thread),
                )
                s_sq.conn.commit()
                folded_filt = s_sq.call(
                    s_sq.lead, v62_native.QUERY,
                    {"kind": "method", "query": "fixture-grid", "limit": 10},
                    "q-filt-folded",
                )
                self.assertEqual(
                    [i["reference"] for i in folded_filt["items"]],
                    [i["reference"] for i in unfolded_filt["items"]],
                )

                # Codex §5 T01 + Claude §5 #5: unfolded module performs 0 research_contexts queries in catalog_query_packet,
                # and every key folded/emptied by v62_lead.pack_brief that catalog query reads is restored!
                op_unf = s_sq.call(
                    s_sq.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Unfolded query count check", "expected_delivery": "Report",
                        "input_refs": [s_sq.materials[0]],
                        "capabilities": [shipped.GRID],
                        "tools": ["gx_task_context", "gx_query_catalog", "gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 2, "job_submissions": 0, "cpu_seconds": 60},
                        "operation_key": "mod-unf-qcnt",
                    },
                    "open-unf-qcnt",
                )
                m_unf = s_sq.bind(op_unf["task_id"])
                mod_row = s_sq.roots._binding(m_unf.thread)
                traced_sql: list[str] = []
                s_sq.conn.set_trace_callback(traced_sql.append)
                try:
                    pkt_unf = v6_native.catalog_query_packet(s_sq.conn, mod_row)
                finally:
                    s_sq.conn.set_trace_callback(None)
                self.assertFalse(pkt_unf.get("full_brief_ref"))
                self.assertEqual(
                    [q for q in traced_sql if "research_contexts" in q], [],
                    f"Unfolded module must not query research_contexts: {traced_sql}",
                )

                # Mechanical cross-check (Claude §5 #5): every catalog-read brief key folded/emptied by pack_brief
                # MUST be in the restore set of v6_native.catalog_query_packet.
                p0_dir = HARNESS_ROOT / "gx_core" / "p0"
                catalog_read_keys: set[str] = set()
                for fname in ("v62_catalog.py", "catalog_index.py", "catalog_resources.py"):
                    t = ast.parse((p0_dir / fname).read_text(encoding="utf-8"))
                    for nd in ast.walk(t):
                        if (isinstance(nd, ast.Call) and isinstance(nd.func, ast.Attribute)
                                and nd.func.attr == "get" and isinstance(nd.func.value, ast.Name)
                                and nd.func.value.id in ("brief", "packet") and nd.args
                                and isinstance(nd.args[0], ast.Constant) and isinstance(nd.args[0].value, str)):
                            catalog_read_keys.add(nd.args[0].value)
                        elif (isinstance(nd, ast.Subscript) and isinstance(nd.value, ast.Name)
                                and nd.value.id in ("brief", "packet")
                                and isinstance(nd.slice, ast.Constant) and isinstance(nd.slice.value, str)):
                            catalog_read_keys.add(nd.slice.value)
                run_folded_keys = {"catalog_discovery", "materials", "nodes", "snapshot_head_seq"}
                # Module-only keys and pack_brief-preserved keys:
                preserved_or_module = {
                    "allowed_method_ids", "allowed_tools", "catalog_access", "goal_version",
                    "harness_policy", "module_id", "module_version", "run_id", "scope", "task_id", "trigger",
                }
                self.assertTrue(
                    catalog_read_keys <= (run_folded_keys | preserved_or_module),
                    f"Unexpected catalog brief keys without restore audit: {sorted(catalog_read_keys - (run_folded_keys | preserved_or_module))}",
                )
                # Verify catalog_query_packet restores all 4 folded run keys from research_contexts!
                lead_restored = v6_native.catalog_query_packet(s_sq.conn, s_sq.roots._binding(s_sq.lead.thread))
                self.assertIn("catalog_discovery", lead_restored)
                self.assertTrue(lead_restored.get("materials"))
                self.assertIn("nodes", lead_restored)
                self.assertIn("snapshot_head_seq", lead_restored)

    def test_02_a0_out_of_band_dual_scope_delivery_telemetry(self):
        """L1 / A0: real _try_prepare -> _ack telemetry covering run/module, verbatim resume, steer downgrade, retries, and explicit unknown."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "tel"
            grid = _write_grid_input(Path(td) / "grid.json")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                conn = s.conn
                rid = s.run_id
                rd = s.roots.delivery
                from gx_core.p0 import activity, team_admission, waits
                budgets = root_delivery.budgets

                def _run_real_prepare_ack(
                    *,
                    thread_id: str,
                    event_id: str,
                    turn_id: str,
                    brief_doc: dict,
                    task_id: str,
                    attempt: int,
                    active: str | None = None,
                    override_binding_after_prepare: dict | None = None,
                    delete_binding_after_prepare: bool = False,
                    raw_text_override: str | None = None,
                    replay_prepare_same_event: bool = False,
                ):
                    text = (
                        raw_text_override
                        if raw_text_override is not None
                        else (v6_native.PREFIX + json.dumps(brief_doc, separators=(",", ":")))
                    )
                    binding_row = {
                        "thread_id": thread_id,
                        "task_id": task_id,
                        "attempt": attempt,
                        "lease_id": f"lease_{task_id}_{attempt}",
                        "brief": text if raw_text_override is None else (v6_native.PREFIX + json.dumps(brief_doc, separators=(",", ":"))),
                        "pool_id": "default",
                        "role": "lead",
                        "state": "assigned",
                        "wait_job_id": None,
                    }
                    ack_binding = None if delete_binding_after_prepare else (
                        {**binding_row, **override_binding_after_prepare}
                        if override_binding_after_prepare
                        else binding_row
                    )
                    with patch.object(rd, "_binding", return_value=binding_row), \
                         patch.object(rd, "_pool", return_value="default"), \
                         patch.object(rd, "_reserve", return_value=(None, None, None)), \
                         patch.object(waits, "prepare_delivery"), \
                         patch.object(budgets, "require_native_metering"), \
                         patch.object(team_admission, "require_capacity"), \
                         patch.object(activity, "require_provider_capacity"), \
                         patch.object(budgets, "release"):
                        rd._try_prepare(thread_id, text, event_id, False, False, f"cli_{event_id}", active)
                        if replay_prepare_same_event:
                            # Same event_id retry after already entering 'sending' must be idempotent
                            row_rep, proceed = rd._try_prepare(thread_id, text, event_id, False, False, f"cli_{event_id}", active)
                            self.assertFalse(proceed)
                            self.assertEqual(row_rep["event_id"], event_id)
                        with patch.object(s.roots, "_binding", return_value=ack_binding), \
                             patch.object(rd, "_settle"):
                            with store.transaction(conn):
                                rd._ack(event_id, turn_id)
                            # Re-ack / duplicate telemetry call must be strictly idempotent!
                            with store.transaction(conn):
                                rd._record_delivery_telemetry(rd._get(event_id), ack_binding, turn_id)

                run_full = {
                    "scope": "run",
                    "capability_summary": {
                        "scope": "run",
                        "counts": {"authorized": 1},
                        "top_ready_methods": [{"ref": shipped.GRID, "entry": "add_node"}],
                        "entries": {"compute": "add_node"},
                    },
                }
                orig_run_full_bytes = len(json.dumps(run_full).encode("utf-8"))
                _run_real_prepare_ack(
                    thread_id="thr_run_1", event_id="start:rk_run_1", turn_id="t1",
                    brief_doc=run_full, task_id="task_1", attempt=1, replay_prepare_same_event=True,
                )
                self.assertEqual(len(json.dumps(run_full).encode("utf-8")), orig_run_full_bytes)

                # New attempt (attempt=2) for same task produces a distinct confirmed telemetry event!
                _run_real_prepare_ack(
                    thread_id="thr_run_1b", event_id="start:rk_run_1:a2", turn_id="t1b",
                    brief_doc=run_full, task_id="task_1", attempt=2,
                )

                # Verbatim brief text on resume: (native_worker.resume_text returns exact PREFIX+json!) -> MUST NOT double-count!
                _run_real_prepare_ack(
                    thread_id="thr_run_1", event_id="resume:t1", turn_id="t1_res",
                    brief_doc=run_full, task_id="task_1", attempt=1,
                    raw_text_override=v6_native.PREFIX + json.dumps(run_full, separators=(",", ":")),
                )

                run_entry = {
                    "scope": "run",
                    "capability_summary": {"scope": "run", "counts": {"authorized": 1}, "entries": {"compute": "add_node"}},
                }
                _run_real_prepare_ack(
                    thread_id="thr_run_2", event_id="start:rk_run_2", turn_id="t2",
                    brief_doc=run_entry, task_id="task_2", attempt=1,
                )

                # Omitted due to budget folding (`full_brief_ref` set) vs brief naturally lacking capability_summary
                run_omit_budget = {"scope": "run", "goal": "summary omitted", "full_brief_ref": "gxa_full_1"}
                _run_real_prepare_ack(
                    thread_id="thr_run_3", event_id="start:rk_run_3", turn_id="t3",
                    brief_doc=run_omit_budget, task_id="task_3", attempt=1,
                )
                run_omit_natural = {"scope": "run", "goal": "legacy brief without summary"}
                _run_real_prepare_ack(
                    thread_id="thr_run_3b", event_id="start:rk_run_3b", turn_id="t3b",
                    brief_doc=run_omit_natural, task_id="task_3b", attempt=1,
                )

                mod_full = {
                    "scope": "module:m_alpha",
                    "capability_summary": {
                        "scope": "module:m_alpha",
                        "counts": {"authorized": 1},
                        "top_ready_methods": [{"ref": shipped.GRID, "entry": "gx_select_capability"}],
                        "entries": {"compute": "gx_select_capability first, then add_node"},
                    },
                }
                _run_real_prepare_ack(
                    thread_id="thr_mod_1", event_id="module_turn:task_m1:a1", turn_id="t4",
                    brief_doc=mod_full, task_id="task_m1", attempt=1,
                )

                # Codex + Claude F2: turn/start downgraded to turn/steer on idle race (same thread_id & turn_id already acked!)
                _run_real_prepare_ack(
                    thread_id="thr_steer_race", event_id="start:rk_prior_winner", turn_id="t_race",
                    brief_doc=run_full, task_id="task_race_0", attempt=1,
                )
                _run_real_prepare_ack(
                    thread_id="thr_steer_race", event_id="start:rk_downgraded_steer", turn_id="t_race",
                    brief_doc=run_full, task_id="task_race_1", attempt=1,
                )
                self.assertEqual(rd._get("start:rk_downgraded_steer")["method"], "turn/steer")

                # Direct brief turn/steer (`active="t_active"`) -> ALSO records confirmed telemetry with delivered_via="steer"!
                _run_real_prepare_ack(
                    thread_id="thr_steer_direct", event_id="lead_turn:task_sd:a1", turn_id="t_active",
                    brief_doc=run_full, task_id="task_sd", attempt=1, active="t_active",
                )
                self.assertEqual(rd._get("lead_turn:task_sd:a1")["method"], "turn/steer")

                # Explicit unknown states (Claude §5 #4 zero silent drops on any failure branch):
                # 1) digest_mismatch, 2) root_rebound, 3) binding_missing, 4) missing assigned + missing binding on start:*
                _run_real_prepare_ack(
                    thread_id="thr_unk_1", event_id="start:rk_unk_digest", turn_id="t6",
                    brief_doc=run_full, task_id="task_u1", attempt=1,
                    override_binding_after_prepare={"brief": v6_native.PREFIX + json.dumps({"scope": "run", "tampered": True})},
                )
                _run_real_prepare_ack(
                    thread_id="thr_unk_2", event_id="start:rk_unk_rebind", turn_id="t7",
                    brief_doc=run_full, task_id="task_u2", attempt=1,
                    override_binding_after_prepare={"attempt": 2},
                )
                _run_real_prepare_ack(
                    thread_id="thr_unk_3", event_id="start:rk_unk_missing", turn_id="t8",
                    brief_doc=run_full, task_id="task_u3", attempt=1,
                    delete_binding_after_prepare=True,
                )
                # Codex R02: ordinary mid-turn steers (REAL Lead segmented corrections + transport:steer) MUST NOT pollute telemetry!
                from gx_core.p0 import v62_reports
                real_lead_bind = s.roots._binding(s.lead.thread)
                corr_chunks = list(v62_reports.correction_messages(
                    {"fingerprint": "fp1", "summary": "S" * 800, "affected_object": "obj1", "source_refs": [s.materials[0]]},
                    512,
                ))
                self.assertGreaterEqual(len(corr_chunks), 2)
                corr_event_ids = []
                for idx_c, chunk in enumerate(corr_chunks):
                    c_eid = f"correction:{real_lead_bind['task_id']}:fp1_{idx_c}:{s.lead.turn}"
                    corr_event_ids.append(c_eid)
                    _run_real_prepare_ack(
                        thread_id=s.lead.thread, event_id=c_eid, turn_id=s.lead.turn,
                        brief_doc=s.brief(s.lead), task_id=real_lead_bind["task_id"],
                        attempt=real_lead_bind["attempt"], active=s.lead.turn,
                        raw_text_override=chunk,
                    )
                tr_eid = f"transport:steer:seg1:{s.lead.turn}"
                _run_real_prepare_ack(
                    thread_id=s.lead.thread, event_id=tr_eid, turn_id=s.lead.turn,
                    brief_doc=s.brief(s.lead), task_id=real_lead_bind["task_id"],
                    attempt=real_lead_bind["attempt"], active=s.lead.turn,
                    raw_text_override="Transport steer wake notice.",
                )

                # Missing assigned event on a first-turn start:* delivery EVEN WHEN live binding happens to match
                # the same brief digest (late_task / attempt=4) -> MUST emit unknown/assigned_missing with task_id=None!
                same_brief_text = v6_native.PREFIX + json.dumps(run_full, separators=(",", ":"))
                late_binding = {
                    "thread_id": "thr_unk_4", "task_id": "late_task", "attempt": 4,
                    "brief": same_brief_text, "pool_id": "default", "role": "lead", "state": "assigned",
                }
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,"
                        "human,interrupt,method,state) VALUES(?,?,?,?,?,0,0,'turn/start','sending')",
                        (rid, "start:rk_no_assigned", "thr_unk_4", "cli_no_assigned", root_delivery._digest(same_brief_text)),
                    )
                with patch.object(s.roots, "_binding", return_value=late_binding), patch.object(rd, "_settle"):
                    with store.transaction(conn):
                        rd._ack("start:rk_no_assigned", "t9")

                rows = root_delivery.delivery_telemetry_rows(conn, rid)
                by_ev = {r["event_id"]: r for r in rows}
                expected_evs = (
                    "start:rk_run_1", "start:rk_run_1:a2", "start:rk_run_2",
                    "start:rk_run_3", "start:rk_run_3b", "module_turn:task_m1:a1",
                    "start:rk_prior_winner", "start:rk_downgraded_steer", "lead_turn:task_sd:a1",
                    "start:rk_unk_digest", "start:rk_unk_rebind", "start:rk_unk_missing", "start:rk_no_assigned",
                )
                for ev in expected_evs:
                    self.assertIn(ev, by_ev, f"Missing telemetry row for {ev}; got {sorted(by_ev)}")
                self.assertNotIn("resume:t1", by_ev, "Verbatim brief text on resume: must not double-count")

                self.assertEqual((by_ev["start:rk_run_1"]["status"], by_ev["start:rk_run_1"]["fold_state"], by_ev["start:rk_run_1"]["scope"]), ("confirmed", "full_cards", "run"))
                self.assertEqual(by_ev["start:rk_run_1"]["delivered_via"], "turn_start")
                self.assertEqual(by_ev["start:rk_run_1"]["delivered_method_refs"], [shipped.GRID])
                self.assertEqual(by_ev["start:rk_run_1"]["delivered_actions"], {shipped.GRID: "add_node"})
                self.assertEqual(by_ev["start:rk_run_1:a2"]["attempt"], 2)

                self.assertEqual((by_ev["start:rk_run_2"]["status"], by_ev["start:rk_run_2"]["fold_state"]), ("confirmed", "entry_only"))
                self.assertEqual(by_ev["start:rk_run_2"]["omit_reason"], "budget_folded_to_entry_only")

                self.assertEqual((by_ev["start:rk_run_3"]["status"], by_ev["start:rk_run_3"]["fold_state"]), ("confirmed", "omitted"))
                self.assertEqual(by_ev["start:rk_run_3"]["omit_reason"], "budget_omitted")
                self.assertEqual(by_ev["start:rk_run_3b"]["omit_reason"], "no_capability_summary_in_brief")

                self.assertEqual((by_ev["module_turn:task_m1:a1"]["status"], by_ev["module_turn:task_m1:a1"]["fold_state"], by_ev["module_turn:task_m1:a1"]["scope"]), ("confirmed", "full_cards", "module:m_alpha"))
                self.assertEqual(by_ev["module_turn:task_m1:a1"]["delivered_actions"], {shipped.GRID: "gx_select_capability"})

                self.assertEqual((by_ev["start:rk_downgraded_steer"]["status"], by_ev["start:rk_downgraded_steer"]["delivered_via"]), ("confirmed", "steer"))
                self.assertEqual((by_ev["lead_turn:task_sd:a1"]["status"], by_ev["lead_turn:task_sd:a1"]["delivered_via"]), ("confirmed", "steer"))

                self.assertEqual((by_ev["start:rk_unk_digest"]["status"], by_ev["start:rk_unk_digest"]["fold_state"], by_ev["start:rk_unk_digest"]["reason"]), ("unknown", "unknown", "digest_mismatch"))
                self.assertEqual((by_ev["start:rk_unk_rebind"]["status"], by_ev["start:rk_unk_rebind"]["fold_state"], by_ev["start:rk_unk_rebind"]["reason"]), ("unknown", "unknown", "root_rebound"))
                self.assertEqual((by_ev["start:rk_unk_missing"]["status"], by_ev["start:rk_unk_missing"]["fold_state"], by_ev["start:rk_unk_missing"]["reason"]), ("unknown", "unknown", "binding_missing"))
                self.assertEqual((by_ev["start:rk_no_assigned"]["status"], by_ev["start:rk_no_assigned"]["fold_state"], by_ev["start:rk_no_assigned"]["reason"]), ("unknown", "unknown", "assigned_missing"))
                self.assertIsNone(by_ev["start:rk_no_assigned"]["task_id"])
                self.assertIsNone(by_ev["start:rk_no_assigned"]["attempt"])
                for c_eid in corr_event_ids:
                    self.assertNotIn(c_eid, by_ev, "Ordinary correction steer must not pollute telemetry")
                self.assertNotIn(tr_eid, by_ev, "Ordinary transport steer must not pollute telemetry")

                ev_reads = conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind LIKE '%.artifact_read'",
                    (rid,),
                ).fetchone()[0]
                self.assertEqual(ev_reads, 0)

    # ------------------------------------------------------------------ A1 (L2.1)
    def test_03_a1_eight_surface_unified_entry_action_and_changed_items(self):
        """L2.1 / A1: same-harness falsification vs 9baf8ce1 across all 8 surfaces, 4 recipient postures, and changed_items final state."""
        probe = r"""
        import json, tempfile
        from pathlib import Path
        from acceptance.harness_refactor.modules.research_study import ResearchStudy
        from gx_core.capabilities import shipped
        from gx_core.p0 import (
            capability_summary, capability_views, catalog_index,
            v62_catalog, v62_native, v62_rounds, v6_native,
        )
        from gx_core.persistence import store

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "a1"
            grid = Path(td) / "grid.json"
            grid.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True,
                "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "c1", "x": 1}],
            }), encoding="utf-8")
            pin_digest = shipped.pin(shipped.GRID)
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "capability_options": [{"method": shipped.GRID, "digest": pin_digest}],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-lead-init")

                # A) select_capability_first module: capabilities=[], explicit method_choices=[shipped.GRID]
                op_sel = s.call(
                    s.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Explicit selection check", "expected_delivery": "Report",
                        "input_refs": [s.materials[0]],
                        "capabilities": [],
                        "method_choices": [shipped.GRID],
                        "tools": [
                            "gx_task_context", "gx_query_catalog", "gx_read_artifact",
                            "gx_select_capability", "gx_decide_revision", "gx_submit_module_report",
                        ],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 120},
                        "operation_key": "mod-sel",
                    },
                    "open-sel",
                )
                m_sel = s.bind(op_sel["task_id"])
                sel_brief = s.brief(m_sel)
                sel_cs = sel_brief.get("capability_summary") or {}
                sel_card = next((c for c in sel_cs.get("top_ready_methods") or () if c.get("ref") == shipped.GRID), {})
                sel_list = s.call(m_sel, v62_native.QUERY, {"kind": "method", "query": "fixture-grid", "limit": 20}, "q-sel-list")
                sel_list_item = next(it for it in sel_list["items"] if it["reference"] == shipped.GRID)
                sel_detail = s.call(m_sel, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-sel-det")
                sel_instr = v62_native.module_instructions(sel_brief)

                from gx_core.errors import ScopeDenied
                direct_refused = False
                direct_refused_err = None
                try:
                    s.call(
                        m_sel, v6_native.DECIDE,
                        {"decision": {"rationale": "Direct submit test", "evidence_refs": [s.materials[0]], "ops": [
                            {"op": "add_node", "capability": shipped.GRID,
                             "inputs": [{"role": "grid", "ref": s.materials[0]}],
                             "parameters": {"operation": "direct"}, "question": "Direct add_node"}
                        ]}},
                        "dec-sel-direct",
                    )
                except ScopeDenied as exc:
                    direct_refused = True
                    direct_refused_err = exc.code

                hint_entry = sel_card.get("entry")
                follow_hint_ok = False
                if hint_entry == "gx_select_capability":
                    de = sel_detail.get("dispatch_example") or {}
                    if de.get("tool") == "gx_select_capability":
                        s.call(m_sel, "gx_select_capability", de["arguments"], "sel-step1")
                        s.call(
                            m_sel, v6_native.DECIDE,
                            {"decision": {"rationale": "Submit after selection", "evidence_refs": [s.materials[0]], "ops": [
                                {"op": "add_node", "capability": shipped.GRID,
                                 "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                 "parameters": {"operation": "direct"}, "question": "After select"}
                            ]}},
                            "dec-sel-after",
                        )
                        follow_hint_ok = True
                elif hint_entry == "add_node":
                    try:
                        s.call(
                            m_sel, v6_native.DECIDE,
                            {"decision": {"rationale": "Follow add_node hint", "evidence_refs": [s.materials[0]], "ops": [
                                {"op": "add_node", "capability": shipped.GRID,
                                 "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                 "parameters": {"operation": "direct"}, "question": "Follow add_node"}
                            ]}},
                            "dec-sel-follow",
                        )
                        follow_hint_ok = True
                    except ScopeDenied:
                        follow_hint_ok = False

                # B) Read-only module (no gx_decide_revision, no gx_select_capability)
                op_ro = s.call(
                    s.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Read-only inventory", "expected_delivery": "Inventory report",
                        "input_refs": [s.materials[0]],
                        "capabilities": [],
                        "tools": ["gx_task_context", "gx_query_catalog", "gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 2, "job_submissions": 0, "cpu_seconds": 60},
                        "operation_key": "mod-ro",
                    },
                    "open-ro",
                )
                m_ro = s.bind(op_ro["task_id"])
                ro_brief = s.brief(m_ro)
                ro_cs = ro_brief.get("capability_summary") or {}
                ro_detail = s.call(m_ro, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-ro-det")
                ro_instr = v62_native.module_instructions(ro_brief)

                ro_delta_snap = {
                    "scope": ro_brief["scope"],
                    "goal_version": 1,
                    "allowed_tools": list(ro_brief["allowed_tools"]),
                    "trigger": {"through_cursor": 10, "changes": [
                        {"event_id": 9, "event": "v62.counterevidence.flagged", "flag_ref": "gxa_flag", "summary": "Adverse finding"}
                    ]},
                    "evidence_refs": ["gxa_flag"],
                    "nodes": [],
                    "branches": [],
                }
                ro_delta = v62_rounds.decision_delta(ro_delta_snap, since_cursor=0)
                ro_offer_opts = ro_delta["generative_offers"][0]["options"] if ro_delta["generative_offers"] else []

                # C) Read-only native subthread calling gx_task_context
                parent_row = s.roots._binding(s.lead.thread)
                parent_before = json.loads(json.dumps(v6_native.brief(parent_row).get("capability_summary")))
                child_ctx = s.roots._child_task_context(
                    "sub_thr_1", "sub_turn_1", "call_sub_1", {}, None, parent_row, "default", None
                )
                parent_after = v6_native.brief(parent_row).get("capability_summary")

                # D) Consultation seat with explicit non-GPU CPU capability grant (NOT hardcoded read-only!)
                op_cons = s.call(
                    s.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "consultation_kind": "consultation",
                        "focus": "Explicit CPU probe consultation", "expected_delivery": "Short answer",
                        "input_refs": [s.materials[0]],
                        "capabilities": [shipped.GRID],
                        "tools": ["gx_task_context", "gx_query_catalog", "gx_decide_revision", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 2, "job_submissions": 1, "cpu_seconds": 60},
                        "operation_key": "mod-cons",
                    },
                    "open-cons",
                )
                m_cons = s.bind(op_cons["task_id"])
                cons_brief = s.brief(m_cons)
                cons_cs = cons_brief.get("capability_summary") or {}
                cons_card = next((c for c in cons_cs.get("top_ready_methods") or () if c.get("ref") == shipped.GRID), {})
                cons_detail = s.call(m_cons, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-cons-det")

                # E) Unknown binding (available_tools=None)
                inputs = v62_catalog._inputs(s.conn, s.run_id)
                unk_detail = catalog_index.query(
                    s.conn, s.run_id, s.brief(s.lead),
                    {"kind": "method", "reference": shipped.GRID}, inputs,
                    available_tools=None,
                )

                # F) changed_items final state: REAL gx_select_capability enable (event 1) -> disable (event 2) after prev_seq!
                s.call(s.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 0}, "sel-ch-0")
                prev_seq = s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0]
                prev_brief = {"scope": "run", "snapshot_head_seq": prev_seq, "capability_summary": {"top_ready_methods": []}}
                s.call(s.lead, "gx_select_capability", {"action": "enable", "method": shipped.GRID, "revision": 1}, "sel-ch-1")
                s.call(s.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 2}, "sel-ch-2")
                last_ev = s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0]
                cur_brief = dict(s.brief(s.lead), snapshot_head_seq=last_ev)
                ch_summary = capability_summary.build_summary(
                    s.conn, s.run_id, cur_brief, inputs, scope="run", previous_brief=prev_brief
                )
                ch_for_grid = [c["state"] for c in (ch_summary.get("changed_items") or ()) if c.get("ref") == shipped.GRID]

                print(json.dumps({
                    "sel_card_entry": sel_card.get("entry"),
                    "sel_card_rev": sel_card.get("rev"),
                    "sel_entries_compute": (sel_cs.get("entries") or {}).get("compute"),
                    "sel_list_action": sel_list_item["entry_action"]["action"],
                    "sel_detail_action": sel_detail["entry_action"]["action"],
                    "sel_list_eq_detail": sel_list_item["entry_action"] == sel_detail["entry_action"],
                    "sel_dispatch_example": sel_detail.get("dispatch_example"),
                    "sel_instr_has_direct": "run ready methods directly" in sel_instr,
                    "direct_refused": direct_refused,
                    "direct_refused_err": direct_refused_err,
                    "follow_hint_ok": follow_hint_ok,
                    "ro_entries_compute": (ro_cs.get("entries") or {}).get("compute"),
                    "ro_detail_has_dispatch": "dispatch_example" in ro_detail,
                    "ro_detail_action": ro_detail["entry_action"]["action"],
                    "ro_instr_has_direct": "run ready methods directly" in ro_instr,
                    "ro_instr_has_pi_questions": "pi_questions" in ro_instr,
                    "ro_offer_opts": ro_offer_opts,
                    "child_ctx_compute": (child_ctx.get("capability_summary") or {}).get("entries", {}).get("compute"),
                    "child_ctx_entries": [c.get("entry") for c in (child_ctx.get("capability_summary") or {}).get("top_ready_methods") or ()],
                    "parent_unmutated": parent_before == parent_after,
                    "cons_card_entry": cons_card.get("entry"),
                    "cons_dispatch_op": (cons_detail.get("dispatch_example") or {}).get("op"),
                    "unk_callable": unk_detail["entry_action"]["callable"],
                    "unk_reason": unk_detail["entry_action"].get("reason"),
                    "unk_has_dispatch": "dispatch_example" in unk_detail,
                    "ch_for_grid": ch_for_grid,
                }))
        """
        base = _run_probe(self._baseline_product, probe)
        cand = _run_probe(REPO_ROOT, probe)

        # Closed state (9baf8ce1) MUST reproduce all A1 bugs:
        self.assertTrue(base["direct_refused"])
        self.assertEqual(base["sel_card_entry"], "add_node", f"9baf8ce1 hardcoded entry=add_node: {base}")
        self.assertFalse(base["follow_hint_ok"], f"Following 9baf8ce1 hint must fail SCOPE_DENIED: {base}")
        self.assertIn("add_node", base["ro_entries_compute"])
        self.assertTrue(base["ro_instr_has_direct"])
        self.assertTrue(base["ro_instr_has_pi_questions"])
        self.assertTrue(any("gx_decide_revision" in o for o in base["ro_offer_opts"]))
        self.assertIn("add_node", base["child_ctx_compute"])
        self.assertTrue(base["unk_callable"])
        self.assertEqual(base["ch_for_grid"], ["enabled"])

        # Open state (Batch 1) MUST unify ALL 8 surfaces & fix changed_items:
        self.assertTrue(cand["direct_refused"])
        self.assertEqual(cand["direct_refused_err"], "SCOPE_DENIED")
        self.assertEqual(cand["sel_card_entry"], "gx_select_capability")
        self.assertEqual(cand["sel_card_rev"], 0)
        self.assertTrue(str(cand["sel_entries_compute"]).startswith("gx_select_capability"))
        self.assertEqual(cand["sel_list_action"], "select_capability_first")
        self.assertTrue(cand["sel_list_eq_detail"])
        self.assertEqual(cand["sel_dispatch_example"]["tool"], "gx_select_capability")
        self.assertEqual(cand["sel_dispatch_example"]["arguments"]["revision"], 0)
        self.assertEqual(cand["sel_dispatch_example"]["after_selection"]["op"], "add_node")
        self.assertFalse(cand["sel_instr_has_direct"])
        self.assertTrue(cand["follow_hint_ok"], f"Following Batch 1 first-screen hint must succeed: {cand}")

        self.assertTrue(str(cand["ro_entries_compute"]).startswith("read_only"))
        self.assertFalse(cand["ro_detail_has_dispatch"])
        self.assertEqual(cand["ro_detail_action"], "read_only")
        self.assertFalse(cand["ro_instr_has_direct"])
        self.assertFalse(cand["ro_instr_has_pi_questions"])
        self.assertEqual(cand["ro_offer_opts"], ["report_findings_and_gaps_via_gx_submit_module_report"])

        self.assertTrue(str(cand["child_ctx_compute"]).startswith("read_only"))
        self.assertTrue(all(e == "read_only" for e in cand["child_ctx_entries"]))
        self.assertTrue(cand["parent_unmutated"])

        self.assertEqual(cand["cons_card_entry"], "add_node")
        self.assertEqual(cand["cons_dispatch_op"], "add_node")

        self.assertFalse(cand["unk_callable"])
        self.assertEqual(cand["unk_reason"], "tool_binding_unknown")
        self.assertFalse(cand["unk_has_dispatch"])

        self.assertEqual(cand["ch_for_grid"], ["disabled"])

        # Codex §2/§5 + Claude F1: seat matrix (select-only, empty-authorized, mixed), subagent tool intersection,
        # and historical cur_seq < live_head changed_items immunity to later disables & PI bans!
        with tempfile.TemporaryDirectory() as td_ext:
            work_ext = Path(td_ext) / "a1_ext"
            grid_ext = _write_grid_input(Path(td_ext) / "grid.json")
            pin_dig = shipped.pin(shipped.GRID)
            with ResearchStudy(
                work_ext,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "capability_options": [{"method": shipped.GRID, "digest": pin_dig}],
                    "input_files": [{"path": str(grid_ext), "role": "grid"}],
                },
            ) as s_ext:
                from gx_core.p0 import pi_method_scope, v62_catalog
                inputs_ext = v62_catalog._inputs(s_ext.conn, s_ext.run_id)
                # 1) Select-only seat (gx_select_capability WITHOUT gx_decide_revision)
                sel_only_brief = {
                    "scope": "module:m_sel_only",
                    "harness_policy": harness_policy.VERSION,
                    "allowed_tools": ["gx_query_catalog", "gx_select_capability", "gx_submit_module_report"],
                    "capability_summary": {
                        "scope": "module:m_sel_only",
                        "counts": {"authorized": 1},
                        "top_ready_methods": [{"ref": shipped.GRID, "entry": "gx_select_capability"}],
                        "entries": {"compute": "gx_select_capability (selection only)"},
                    },
                }
                sel_only_instr = v62_native.module_instructions(sel_only_brief)
                self.assertNotIn("You can commission its Job in this turn", sel_only_instr)
                self.assertIn("report recommended compute runs to the Run Lead", sel_only_instr)

                # 2) Mixed seat (one direct card + one explicit-select card)
                mixed_brief = {
                    "scope": "module:m_mixed",
                    "harness_policy": harness_policy.VERSION,
                    "allowed_tools": ["gx_query_catalog", "gx_select_capability", "gx_decide_revision", "gx_submit_module_report"],
                    "capability_summary": {
                        "scope": "module:m_mixed",
                        "counts": {"authorized": 2},
                        "top_ready_methods": [
                            {"ref": shipped.GRID, "entry": "add_node"},
                            {"ref": "other-method@1", "entry": "gx_select_capability"},
                        ],
                    },
                }
                mixed_instr = v62_native.module_instructions(mixed_brief)
                self.assertIn("as shown on each card", mixed_instr)
                self.assertIn("follow each card's entry", mixed_instr)

                # 3) Empty-authorized REAL DB-backed module (capabilities=[], method_choices=[], authorized=0)
                s_ext.call(s_ext.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-ext-init")
                op_emp = s_ext.call(
                    s_ext.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Empty authorized compute check", "expected_delivery": "Report",
                        "input_refs": [s_ext.materials[0]],
                        "capabilities": [],
                        "tools": ["gx_task_context", "gx_query_catalog", "gx_decide_revision", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 2, "job_submissions": 1, "cpu_seconds": 60},
                        "operation_key": "mod-empty-auth",
                    },
                    "open-empty-auth",
                )
                m_emp = s_ext.bind(op_emp["task_id"])
                emp_brief = s_ext.brief(m_emp)
                empty_cs = emp_brief.get("capability_summary") or {}
                self.assertEqual(empty_cs["counts"]["authorized"], 0)
                self.assertEqual(empty_cs["entries"]["compute"], "none_authorized_in_scope")
                empty_instr = v62_native.module_instructions(emp_brief)
                self.assertIn("no authorized compute methods are currently in scope", empty_instr)

                # 4) Historical cur_seq < live_head changed_items immunity (Codex + Claude F1):
                #    event 1 enables GRID at cur_seq=ev1; event 2 disables GRID; event 3 records PI ban!
                #    Reconstructing at (prev_seq, cur_seq=ev1) MUST still report GRID="enabled"!
                s_ext.call(s_ext.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 0}, "hist-0")
                prev_sq = s_ext.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s_ext.run_id,)).fetchone()[0]
                s_ext.call(s_ext.lead, "gx_select_capability", {"action": "enable", "method": shipped.GRID, "revision": 1}, "hist-1")
                ev_at_enable = s_ext.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s_ext.run_id,)).fetchone()[0]
                s_ext.call(s_ext.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 2}, "hist-2")
                with store.transaction(s_ext.conn):
                    store.append_event(
                        s_ext.conn, run_id=s_ext.run_id, kind=pi_method_scope.EVENT, actor="pi",
                        subject_kind="goal", subject_id=s_ext.run_id,
                        payload={"goal_version": 1, "clauses": [], "applied": [], "allowed_methods": []},
                    )
                hist_cs = capability_summary.build_summary(
                    s_ext.conn, s_ext.run_id,
                    dict(s_ext.brief(s_ext.lead), snapshot_head_seq=ev_at_enable),
                    inputs_ext, scope="run",
                    previous_brief={"scope": "run", "snapshot_head_seq": prev_sq, "capability_summary": {"top_ready_methods": []}},
                    available_tools=v6_native.lead_tool_names(s_ext.brief(s_ext.lead), conn=s_ext.conn, run_id=s_ext.run_id),
                )
                hist_states = [c["state"] for c in (hist_cs.get("changed_items") or ()) if c.get("ref") == shipped.GRID]
                self.assertEqual(hist_states, ["enabled"], f"Future disable/PI-ban leaked into historical cur_seq: {hist_cs}")

                # 4b) Codex R02 historical future-enable control: disable GRID, fix (prev_sq, cur_sq),
                #     build_summary has NO GRID card & NO relevant_ready; then RE-ENABLE GRID at cur_sq+1;
                #     rebuilding the exact same (prev_sq, cur_sq) MUST NOT leak GRID card or relevant_ready!
                ev_after_disable = s_ext.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s_ext.run_id,)).fetchone()[0]
                # Emit one benign event so cur_sq > ev_after_disable while GRID is still disabled
                with store.transaction(s_ext.conn):
                    cur_sq_dis = store.append_event(
                        s_ext.conn, run_id=s_ext.run_id, kind="v6.test.marker", actor="test",
                        subject_kind="run", subject_id=s_ext.run_id, payload={},
                    )
                prev_unfolded_no_grid = {
                    "scope": "run",
                    "snapshot_head_seq": ev_after_disable,
                    "capability_summary": {"top_ready_methods": [{"ref": "other-ready@1", "entry": "add_node"}]},
                }
                cur_brief_dis = dict(s_ext.brief(s_ext.lead), snapshot_head_seq=cur_sq_dis)
                lead_tools_ext = v6_native.lead_tool_names(s_ext.brief(s_ext.lead), conn=s_ext.conn, run_id=s_ext.run_id)
                before_reenable = capability_summary.build_summary(
                    s_ext.conn, s_ext.run_id, cur_brief_dis, inputs_ext, scope="run",
                    previous_brief=prev_unfolded_no_grid, available_tools=lead_tools_ext,
                )
                self.assertNotIn(shipped.GRID, [m["ref"] for m in before_reenable.get("top_ready_methods") or ()])
                self.assertFalse(any(c.get("ref") == shipped.GRID for c in before_reenable.get("changed_items") or ()))
                # Now re-enable GRID AFTER cur_sq_dis!
                s_ext.call(s_ext.lead, "gx_select_capability", {"action": "enable", "method": shipped.GRID, "revision": 3}, "hist-reenable")
                after_reenable = capability_summary.build_summary(
                    s_ext.conn, s_ext.run_id, cur_brief_dis, inputs_ext, scope="run",
                    previous_brief=prev_unfolded_no_grid, available_tools=lead_tools_ext,
                )
                self.assertNotIn(
                    shipped.GRID,
                    [m["ref"] for m in after_reenable.get("top_ready_methods") or ()],
                    f"Future re-enable leaked add_node card into historical cur_seq: {after_reenable}",
                )
                self.assertFalse(
                    any(c.get("ref") == shipped.GRID for c in after_reenable.get("changed_items") or ()),
                    f"Future re-enable leaked relevant_ready into historical cur_seq: {after_reenable}",
                )

                # 4c) Codex Impl R01 §2 + Claude Impl R01 B1a & B1b (fresh Run with ZERO prior capability changes):
                #     - B1b / Codex Case A: before any capability_views.EVENT, GRID is initially add_node;
                #       disabling GRID later MUST NOT mutate historical (prev0, cur0] card entry (stays add_node)!
                #     - Codex Case B: re-enabling GRID at cur1, then disabling at cur1+1 -> historical (prev1, cur1]
                #       card entry MUST stay add_node (NOT read_only) and changed_items stays enabled!
                #     - B1a bidirectional: future intent BAN_TYPES ban MUST NOT drop GRID from pre-ban cur_seq;
                #       future ban revocation MUST NOT erase a ban that was active at during-ban cur_seq!
                work_hist = Path(td_ext) / "a1_hist_full"
                with ResearchStudy(
                    work_hist,
                    spec_updates={
                        "research_effort": "medium",
                        "capabilities": [shipped.GRID, shipped.ARTIFACT_ANALYSIS],
                        "capability_options": [{"method": shipped.GRID, "digest": pin_dig}],
                        "input_files": [{"path": str(grid_ext), "role": "grid"}],
                    },
                ) as sh:
                    sh_inputs = v62_catalog._inputs(sh.conn, sh.run_id)
                    sh_lead_brief = sh.brief(sh.lead)
                    sh_tools = v6_native.lead_tool_names(sh_lead_brief, conn=sh.conn, run_id=sh.run_id)
                    ev_prev0 = sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]
                    sh.call(sh.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-sh-0")
                    ev_cur0 = sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]
                    prev0_b = {"scope": "run", "snapshot_head_seq": ev_prev0, "capability_summary": {"top_ready_methods": []}}
                    cur0_b = dict(sh_lead_brief, snapshot_head_seq=ev_cur0)

                    # Before any capability_views.EVENT: GRID is add_node
                    cs0_before = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur0_b, sh_inputs, scope="run", previous_brief=prev0_b, available_tools=sh_tools,
                    )
                    grid0_before = next(m for m in cs0_before["top_ready_methods"] if m["ref"] == shipped.GRID)
                    self.assertEqual(grid0_before["entry"], "add_node")

                    # Now disable GRID (first capability_views.EVENT -> mutates v6_goals.capabilities_json!)
                    sh.call(sh.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 0}, "sh-dis-1")
                    ev_after_dis1 = sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]

                    # Rebuilding (ev_prev0, ev_cur0] MUST still show GRID as add_node (NOT gx_select_capability)!
                    cs0_after = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur0_b, sh_inputs, scope="run", previous_brief=prev0_b, available_tools=sh_tools,
                    )
                    grid0_after = next((m for m in cs0_after["top_ready_methods"] if m["ref"] == shipped.GRID), None)
                    self.assertIsNotNone(grid0_after, f"B1b failed: GRID disappeared from pre-change snapshot: {cs0_after}")
                    self.assertEqual(grid0_after["entry"], "add_node", f"B1b/Codex Case A drifted: {grid0_after}")

                    # Case B: Re-enable GRID at ev_cur1, capture summary, then disable GRID at ev_cur1+1!
                    sh.call(sh.lead, "gx_select_capability", {"action": "enable", "method": shipped.GRID, "revision": 1}, "sh-en-2")
                    ev_cur1 = sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]
                    prev1_b = {"scope": "run", "snapshot_head_seq": ev_after_dis1, "capability_summary": {"top_ready_methods": []}}
                    cur1_b = dict(sh_lead_brief, snapshot_head_seq=ev_cur1)
                    cs1_before = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur1_b, sh_inputs, scope="run", previous_brief=prev1_b, available_tools=sh_tools,
                    )
                    grid1_before = next(m for m in cs1_before["top_ready_methods"] if m["ref"] == shipped.GRID)
                    self.assertEqual(grid1_before["entry"], "add_node")

                    sh.call(sh.lead, "gx_select_capability", {"action": "disable", "method": shipped.GRID, "revision": 2}, "sh-dis-3")
                    cs1_after = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur1_b, sh_inputs, scope="run", previous_brief=prev1_b, available_tools=sh_tools,
                    )
                    grid1_after = next((m for m in cs1_after["top_ready_methods"] if m["ref"] == shipped.GRID), None)
                    self.assertIsNotNone(grid1_after, f"Codex Case B: GRID disappeared: {cs1_after}")
                    self.assertEqual(grid1_after["entry"], "add_node", f"Codex Case B drifted to {grid1_after}")
                    self.assertEqual(
                        [c["state"] for c in (cs1_after.get("changed_items") or ()) if c.get("ref") == shipped.GRID],
                        ["enabled"],
                    )

                    # Re-enable GRID so it is active before testing Claude B1a bidirectional intent.BAN_TYPES!
                    sh.call(sh.lead, "gx_select_capability", {"action": "enable", "method": shipped.GRID, "revision": 3}, "sh-en-4")
                    ev_pre_ban = sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]
                    cur_pre_ban_b = dict(sh_lead_brief, snapshot_head_seq=ev_pre_ban)
                    prev_pre_ban_b = {"scope": "run", "snapshot_head_seq": ev_cur1, "capability_summary": {"top_ready_methods": []}}

                    # Commit a REAL intent BAN on GRID AFTER ev_pre_ban via operator.submit!
                    from gx_core.p0 import intent_text, operator as p0_operator
                    def _commit_ban(mid_key: str, exp_ver: int, val):
                        act = {"kind": "change", "items": [{"item_id": "ban_grid_1", "item_type": "method_ban", "expected_version": exp_ver, "value": val}]}
                        res = p0_operator.submit(p0_operator.local_context(sh.conn), sh.run_id, act, mid_key)["result"]
                        if isinstance(res, dict) and res.get("status") == "awaiting_confirmation":
                            intent_text.mark_displayed_together(sh.conn, [(mid_key, res)])
                            conf = {"kind": "confirm", "change_id": res["change_id"], "preview_sha256": res["preview_sha256"]}
                            if res.get("required_confirmation"):
                                conf["acknowledge_consequences"] = res["required_confirmation"]["acknowledge_consequences"]
                            res = p0_operator.submit(p0_operator.local_context(sh.conn), sh.run_id, conf, f"{mid_key}-ok")["result"]
                        self.assertEqual(res["status"], "committed")
                        return sh.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sh.run_id,)).fetchone()[0]

                    ev_ban_commit = _commit_ban("ban-grid-v1", 0, {"forbidden_capabilities": [shipped.GRID]})

                    # B1a direction 1 (future ban): rebuilding at ev_pre_ban MUST STILL include GRID as add_node!
                    cs_pre_ban_after_ban = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur_pre_ban_b, sh_inputs, scope="run",
                        previous_brief=prev_pre_ban_b, available_tools=sh_tools,
                    )
                    grid_pre_ban = next((m for m in cs_pre_ban_after_ban["top_ready_methods"] if m["ref"] == shipped.GRID), None)
                    self.assertIsNotNone(grid_pre_ban, f"Claude B1a future ban leaked into pre-ban cur_seq: {cs_pre_ban_after_ban}")
                    self.assertEqual(grid_pre_ban["entry"], "add_node")

                    # While ban is active at ev_ban_commit, GRID MUST be excluded!
                    cur_during_ban_b = dict(sh_lead_brief, snapshot_head_seq=ev_ban_commit)
                    prev_during_ban_b = {"scope": "run", "snapshot_head_seq": ev_pre_ban, "capability_summary": {"top_ready_methods": []}}
                    cs_during_ban = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur_during_ban_b, sh_inputs, scope="run",
                        previous_brief=prev_during_ban_b, available_tools=sh_tools,
                    )
                    self.assertNotIn(shipped.GRID, [m["ref"] for m in cs_during_ban["top_ready_methods"]])

                    # Now REVOKE the ban AFTER ev_ban_commit via operator.submit!
                    _commit_ban("ban-grid-v2-revoke", 1, None)

                    # B1a direction 2 (future revocation): rebuilding at ev_ban_commit MUST STILL exclude GRID!
                    cs_during_after_revoke = capability_summary.build_summary(
                        sh.conn, sh.run_id, cur_during_ban_b, sh_inputs, scope="run",
                        previous_brief=prev_during_ban_b, available_tools=sh_tools,
                    )
                    self.assertNotIn(
                        shipped.GRID,
                        [m["ref"] for m in cs_during_after_revoke["top_ready_methods"]],
                        f"Claude B1a future ban revocation erased historical ban: {cs_during_after_revoke}",
                    )
                    # Live summary AFTER revocation sees GRID back as add_node!
                    cs_live_after_revoke = capability_summary.build_summary(
                        sh.conn, sh.run_id, sh_lead_brief, sh_inputs, scope="run",
                        previous_brief=None, available_tools=sh_tools,
                    )
                    self.assertIn(shipped.GRID, [m["ref"] for m in cs_live_after_revoke["top_ready_methods"]])

                # 4d) Codex R02 §1 + Claude R02 §4: unbound prospective options, mismatched provider/provider_digest,
                #     positive matching control, and future PINNED event must NEVER leak across historical cursor!
                from gx_core.p0 import v62_catalog as _v62_cat
                grid_installed_card = next(
                    (m for m in catalog_index.installed_methods(registered_only=False)
                     if m.get("capability_version") == shipped.GRID),
                    None,
                )
                grid_cases = [
                    ("unbound_prospective", [{"method": shipped.GRID, "provider": "org.gx.pending-grid@1.0.0"}], 1, False),
                    (
                        "mismatched_provider_digest",
                        [{
                            "method": shipped.GRID,
                            "provider": "org.gx.pending-grid@1.0.0",
                            "digest": shipped.pin(shipped.GRID),
                            "provider_digest": "0" * 64,
                        }],
                        1,
                        False,
                    ),
                    ("matching_digest_positive", [{"method": shipped.GRID, "digest": shipped.pin(shipped.GRID)}], 2, True),
                ]
                for case_name, cap_opts, exp_auth, exp_grid in grid_cases:
                    with tempfile.TemporaryDirectory() as td_opt:
                        opt_work = Path(td_opt) / case_name
                        opt_mat = Path(td_opt) / "grid.json"
                        opt_mat.write_text(json.dumps({"rows": [{"x": 1, "y": 2}]}), encoding="utf-8")
                        with ResearchStudy(
                            opt_work,
                            spec_updates={
                                "research_effort": "medium",
                                "capabilities": [shipped.ARTIFACT_ANALYSIS],
                                "capability_options": cap_opts,
                                "input_files": [{"role": "grid", "path": str(opt_mat)}],
                            },
                        ) as opt_s:
                            opt_brief = opt_s.brief(opt_s.lead)
                            opt_inputs = _v62_cat._inputs(opt_s.conn, opt_s.run_id)
                            opt_tools = v6_native.lead_tool_names(opt_brief, conn=opt_s.conn, run_id=opt_s.run_id)
                            ev_prev = opt_s.conn.execute(
                                "SELECT MAX(event_id) FROM events WHERE run_id=?", (opt_s.run_id,)
                            ).fetchone()[0]
                            opt_s.call(opt_s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-a")
                            ev_cur = opt_s.conn.execute(
                                "SELECT MAX(event_id) FROM events WHERE run_id=?", (opt_s.run_id,)
                            ).fetchone()[0]
                            prev_b = dict(opt_brief, snapshot_head_seq=ev_prev)
                            cur_b = dict(opt_brief, snapshot_head_seq=ev_cur)
                            # Live at cur == live_head
                            cs_live = capability_summary.build_summary(
                                opt_s.conn, opt_s.run_id, cur_b, opt_inputs,
                                scope="run", previous_brief=prev_b, available_tools=opt_tools,
                            )
                            self.assertEqual(cs_live["counts"]["authorized"], exp_auth, f"{case_name} live: {cs_live}")
                            self.assertEqual(
                                any(m["ref"] == shipped.GRID for m in cs_live["top_ready_methods"]),
                                exp_grid,
                                f"{case_name} live grid: {cs_live}",
                            )
                            # Advance live_head via an unrelated catalog query (zero auth changes) and rebuild (ev_prev, ev_cur]
                            opt_s.call(opt_s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.ARTIFACT_ANALYSIS}, "q-post")
                            ev_after = opt_s.conn.execute(
                                "SELECT MAX(event_id) FROM events WHERE run_id=?", (opt_s.run_id,)
                            ).fetchone()[0]
                            self.assertGreater(ev_after, ev_cur)
                            cs_hist = capability_summary.build_summary(
                                opt_s.conn, opt_s.run_id, cur_b, opt_inputs,
                                scope="run", previous_brief=prev_b, available_tools=opt_tools,
                            )
                            self.assertEqual(cs_hist["counts"]["authorized"], exp_auth, f"{case_name} hist: {cs_hist}")
                            self.assertEqual(
                                any(m["ref"] == shipped.GRID for m in cs_hist["top_ready_methods"]),
                                exp_grid,
                                f"{case_name} hist grid: {cs_hist}",
                            )
                            # Claude R02 §4: verify future PINNED event after ev_cur does not leak into historical cur_seq!
                            if case_name == "unbound_prospective" and grid_installed_card is not None:
                                future_pin = capability_views.catalog_pin(grid_installed_card)
                                with store.transaction(opt_s.conn):
                                    capability_views.save_pins(opt_s.conn, opt_s.run_id, [future_pin])
                                cs_hist_after_pin = capability_summary.build_summary(
                                    opt_s.conn, opt_s.run_id, cur_b, opt_inputs,
                                    scope="run", previous_brief=prev_b, available_tools=opt_tools,
                                )
                                self.assertEqual(cs_hist_after_pin["counts"]["authorized"], 1, f"future PINNED leaked: {cs_hist_after_pin}")
                                self.assertNotIn(shipped.GRID, [m["ref"] for m in cs_hist_after_pin["top_ready_methods"]])
                                cs_live_after_pin = capability_summary.build_summary(
                                    opt_s.conn, opt_s.run_id, opt_brief, opt_inputs,
                                    scope="run", previous_brief=None, available_tools=opt_tools,
                                )
                                self.assertEqual(cs_live_after_pin["counts"]["authorized"], 2, f"live after PINNED: {cs_live_after_pin}")

                # 4e) Codex R02 §2: shared workspace cross-run ban/revoke/re-ban bidirectional replay + inherited ban
                with tempfile.TemporaryDirectory() as td_ws:
                    ws_work = Path(td_ws) / "ws_shared"
                    ws_work.mkdir(parents=True, exist_ok=True)
                    ws_state = ws_work / "state"
                    ws_mat = Path(td_ws) / "grid.json"
                    ws_mat.write_text(json.dumps({"rows": [{"x": 1, "y": 2}]}), encoding="utf-8")
                    run_budget = {
                        "job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
                        "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
                    }
                    ws_budget = {k: v * 4 for k, v in run_budget.items()}
                    base_ws_spec = {
                        "research_effort": "medium",
                        "capabilities": [shipped.ARTIFACT_ANALYSIS, shipped.GRID],
                        "input_files": [{"role": "grid", "path": str(ws_mat)}],
                        "run_budget": run_budget,
                        "workspace_budget": ws_budget,
                        "turn_token_budget": 1000,
                    }

                    def _start_ws_run(run_key: str, goal_text: str, spec_override: dict | None = None) -> str:
                        cfg_p = ws_work / f"goal_{run_key}.json"
                        cfg_p.write_text(json.dumps({**base_ws_spec, **(spec_override or {})}), encoding="utf-8")
                        res = subprocess.run(
                            [
                                sys.executable, "-B", str(REPO_ROOT / "bin/gx-p0"), "research",
                                "--state", str(ws_state),
                                "--goal", goal_text,
                                "--goal-config", str(cfg_p),
                                "--run-key", run_key,
                                "--timeout", "0.001",
                            ],
                            env={**os.environ, "GX_CODEX_OFFLINE": "1"},
                            text=True, capture_output=True, timeout=30,
                        )
                        self.assertIn(res.returncode, {0, 75}, f"{run_key} start failed: {res.stderr} {res.stdout}")
                        out = json.loads(res.stdout)
                        self.assertEqual(out.get("goal_status"), "OPEN")
                        return out["run_id"]

                    shared_goal = "Shared workspace research goal"
                    run_a = _start_ws_run("ws-run-a", shared_goal)
                    run_b = _start_ws_run("ws-run-b", shared_goal)
                    self.assertNotEqual(run_a, run_b)

                    ws_conn = store.open_store(ws_state / "gx.db")
                    try:
                        b_task = ws_conn.execute(
                            "SELECT context_ref FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                            (run_b,),
                        ).fetchone()
                        self.assertIsNotNone(b_task)
                        b_ctx = ws_conn.execute(
                            "SELECT snapshot_json FROM research_contexts WHERE context_ref=?",
                            (b_task["context_ref"],),
                        ).fetchone()
                        b_brief_orig = json.loads(b_ctx["snapshot_json"])
                        b_inputs = _v62_cat._inputs(ws_conn, run_b)
                        b_tools = v6_native.lead_tool_names(b_brief_orig, conn=ws_conn, run_id=run_b)

                        from gx_core.p0 import intent_text as _it, operator as _op
                        def _ws_commit_on_a(mid_key: str, exp_ver: int, val):
                            act = {"kind": "change", "items": [{"item_id": "ws_ban_grid", "item_type": "method_ban", "expected_version": exp_ver, "value": val}]}
                            res = _op.submit(_op.local_context(ws_conn), run_a, act, mid_key)["result"]
                            if isinstance(res, dict) and res.get("status") == "awaiting_confirmation":
                                _it.mark_displayed_together(ws_conn, [(mid_key, res)])
                                conf = {"kind": "confirm", "change_id": res["change_id"], "preview_sha256": res["preview_sha256"]}
                                if res.get("required_confirmation"):
                                    conf["acknowledge_consequences"] = res["required_confirmation"]["acknowledge_consequences"]
                                res = _op.submit(_op.local_context(ws_conn), run_a, conf, f"{mid_key}-ok")["result"]
                            self.assertEqual(res["status"], "committed")
                            b_head = ws_conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_b,)).fetchone()[0]
                            a_head = ws_conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_a,)).fetchone()[0]
                            return b_head, a_head

                        def _b_grid_entry(seq: int) -> str | None:
                            cs = capability_summary.build_summary(
                                ws_conn, run_b, dict(b_brief_orig, snapshot_head_seq=seq), b_inputs,
                                scope="run", previous_brief=b_brief_orig, available_tools=b_tools,
                            )
                            card = next((m for m in cs["top_ready_methods"] if m["ref"] == shipped.GRID), None)
                            return card.get("entry") if isinstance(card, dict) else None

                        # Step 1: Ban GRID on A -> propagated to B (B's v6.intent.changed < A's intent.committed!)
                        ev_b_ban, ev_a_ban = _ws_commit_on_a("ws-ban-1", 0, {"forbidden_capabilities": [shipped.GRID]})
                        self.assertLess(ev_b_ban, ev_a_ban, "Expected B's v6.intent.changed to precede A's intent.committed")
                        self.assertIsNone(_b_grid_entry(ev_b_ban), "B live at ban snapshot must exclude GRID")

                        # Open sibling Run C WHILE ban v1 is active (inherits v1 without local v6.intent.changed!)
                        run_c = _start_ws_run(
                            "ws-run-c",
                            shared_goal,
                            {
                                "capabilities": [shipped.ARTIFACT_ANALYSIS],
                                "capability_options": [{"method": shipped.GRID, "digest": shipped.pin(shipped.GRID)}],
                            },
                        )
                        c_task = ws_conn.execute(
                            "SELECT context_ref FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                            (run_c,),
                        ).fetchone()
                        self.assertIsNotNone(c_task)
                        c_ctx = ws_conn.execute(
                            "SELECT snapshot_json FROM research_contexts WHERE context_ref=?",
                            (c_task["context_ref"],),
                        ).fetchone()
                        c_brief_orig = json.loads(c_ctx["snapshot_json"])
                        c_inputs = _v62_cat._inputs(ws_conn, run_c)
                        c_tools = v6_native.lead_tool_names(c_brief_orig, conn=ws_conn, run_id=run_c)
                        ev_c_init = ws_conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_c,)).fetchone()[0]

                        # Step 2: Revoke ban on A -> propagated to B and C
                        ev_b_revoke, ev_a_revoke = _ws_commit_on_a("ws-ban-2-revoke", 1, None)
                        self.assertLess(ev_b_revoke, ev_a_revoke)
                        # B live at revoke has GRID/add_node, AND historical rebuild at ev_b_ban STILL excludes GRID!
                        self.assertEqual(_b_grid_entry(ev_b_revoke), "add_node")
                        self.assertIsNone(_b_grid_entry(ev_b_ban), "Codex R02 §2: revoke leaked into B's earlier ban snapshot!")
                        # C historical rebuild at ev_c_init (inherited ban) STILL excludes GRID after revoke,
                        # whereas C live AFTER revoke sees GRID become selectable (authorized=2)!
                        cs_c_hist = capability_summary.build_summary(
                            ws_conn, run_c, dict(c_brief_orig, snapshot_head_seq=ev_c_init), c_inputs,
                            scope="run", previous_brief=c_brief_orig, available_tools=c_tools,
                        )
                        self.assertNotIn(shipped.GRID, [m["ref"] for m in cs_c_hist["top_ready_methods"]])
                        self.assertEqual(cs_c_hist["counts"]["authorized"], 1)
                        cs_c_live = capability_summary.build_summary(
                            ws_conn, run_c, c_brief_orig, c_inputs,
                            scope="run", previous_brief=None, available_tools=c_tools,
                        )
                        self.assertIn(shipped.GRID, [m["ref"] for m in cs_c_live["top_ready_methods"]])
                        self.assertEqual(cs_c_live["counts"]["authorized"], 2)

                        # Step 3: Re-ban on A -> propagated to B
                        ev_b_reban, ev_a_reban = _ws_commit_on_a("ws-ban-3-reban", 2, {"forbidden_capabilities": [shipped.GRID]})
                        self.assertLess(ev_b_reban, ev_a_reban)
                        # B live at reban excludes GRID; historical rebuild at ev_b_revoke STILL has GRID/add_node;
                        # historical rebuild at ev_b_ban STILL excludes GRID!
                        self.assertIsNone(_b_grid_entry(ev_b_reban))
                        self.assertEqual(_b_grid_entry(ev_b_revoke), "add_node", "Codex R02 §2: re-ban erased B's revoke snapshot!")
                        self.assertIsNone(_b_grid_entry(ev_b_ban))
                    finally:
                        ws_conn.close()

                # 5) Subagent tool intersection with parent bound tools (Codex Q2)
                parent_narrow = dict(s_ext.roots._binding(s_ext.lead.thread))
                parent_narrow["tool_names_json"] = json.dumps(["gx_read_artifact", "gx_task_context"])
                narrow_child_tools = s_ext.roots._native_child_tools(parent_narrow)
                self.assertEqual(narrow_child_tools, frozenset({"gx_read_artifact", "gx_task_context"}))
                self.assertNotIn("gx_query_catalog", narrow_child_tools)

    # ------------------------------------------------------------------ C (L4)
    def test_04_c_recipe_four_stage_zero_new_tables_and_through_event(self):
        """L4 / C: 11th closed run exact-ref, 4-stage staged unarchived candidate adoption (zero new tables), and through_event."""
        METER_CAP = "meter-telemetry-ingest@1"

        def _write_telemetry(path: Path, *, site_id: str = "S1", m1: float = 10.0) -> Path:
            path.write_text(json.dumps({
                "site_id": site_id,
                "intervals": [
                    {"ts": "2026-12-17T00:00:00Z", "main_kwh": m1, "submeters": {"a": m1 * 0.6, "b": m1 * 0.4}},
                    {"ts": "2026-12-17T01:00:00Z", "main_kwh": m1 + 2.0, "submeters": {"a": (m1 + 2.0) * 0.6, "b": (m1 + 2.0) * 0.4}},
                ],
                "reported_loss_kwh": 0.0,
            }), encoding="utf-8")
            return path

        # Build a shared temp DB with 1 authentic settled+closed Run cloned into 11 same-project runs,
        # 1 cross-project run, 1 active target run, and 1 post-cursor closed run — then run the EXACT SAME
        # read/instantiate/decision_for probe against BOTH frozen 9baf8ce1 and Batch 1!
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "c_src"
            telem1 = _write_telemetry(Path(td) / "telemetry_a.json", site_id="S1", m1=10.0)
            telem2 = _write_telemetry(Path(td) / "telemetry_b.json", site_id="S2", m1=20.0)
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(telem1), "role": "raw_telemetry_a"},
                        {"path": str(telem2), "role": "raw_telemetry_b"},
                    ],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-src-init")
                adopted = s.call(
                    s.lead, v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Execute 2-step telemetry ingest chain for recipe provenance.",
                            "evidence_refs": [s.materials[0], s.materials[1]],
                            "ops": [
                                {**make_branch_op("b_src"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 600}},
                                {
                                    "op": "add_node", "branch": "local:b_src", "node": "local:s1",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                                    "parameters": {}, "question": "Step 1",
                                },
                                {
                                    "op": "add_node", "branch": "local:b_src", "node": "local:s2",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[1]}],
                                    "depends_on": ["local:s1"],
                                    "parameters": {}, "question": "Step 2",
                                },
                            ],
                        }
                    },
                    "dec-src-2step",
                )
                n1 = adopted["aliases"]["local:s1"]
                n2 = adopted["aliases"]["local:s2"]
                self.assertEqual(s.settle(n1)["status"], "SUCCEEDED")
                self.assertEqual(s.settle(n2)["status"], "SUCCEEDED")
                # Close the source run
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_goals SET status='CLOSED' WHERE run_id=?", (s.run_id,))
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.goal.closed", actor="test",
                        subject_kind="run", subject_id=s.run_id, payload={"goal_version": 1},
                    )
                    proj_ref = s.conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                    # Clone 10 MORE closed runs in the SAME project (so s.run_id is the 11th closed run back!)
                    for i in range(1, 11):
                        _clone_closed_run_as_sibling(
                            s.conn, src_run_id=s.run_id, new_run_id=f"r_closed_{i:02d}",
                            project_ref=proj_ref, step_param_tag=f"p{i}",
                        )
                    # Clone 1 closed run in ANOTHER project (must stay invisible!)
                    _clone_closed_run_as_sibling(
                        s.conn, src_run_id=s.run_id, new_run_id="r_other_proj",
                        project_ref="proj_unrelated_other", step_param_tag="other",
                    )
                src_run_id = s.run_id
                src_branch_id = s.conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=? LIMIT 1", (src_run_id,)).fetchone()[0]

                # Open target active Run in the SAME state DB & SAME project_ref!
                target_rid = "r_target_active"
                with store.transaction(s.conn):
                    r_src = dict(s.conn.execute("SELECT * FROM runs WHERE run_id=?", (src_run_id,)).fetchone())
                    r_src["run_id"] = target_rid
                    r_src["status"] = "RUNNING"
                    r_src["budget_ref"] = None
                    cols = list(r_src.keys())
                    s.conn.execute(f"INSERT INTO runs({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", [r_src[c] for c in cols])
                orig_mat = dict(s.conn.execute("SELECT kind, media_type FROM artifacts WHERE artifact_ref=?", (s.materials[0],)).fetchone())
                svc_t = ArtifactService(s.conn)
                t_mat_0 = svc_t.publish_bytes(
                    namespace=f"{target_rid}/inputs", rel_path="target_a.json",
                    kind=orig_mat["kind"], media_type=orig_mat["media_type"], data=telem1.read_bytes(),
                    run_id=target_rid, origin="INGEST", actor="pi",
                ).artifact_ref
                t_mat_1 = svc_t.publish_bytes(
                    namespace=f"{target_rid}/inputs", rel_path="target_b.json",
                    kind=orig_mat["kind"], media_type=orig_mat["media_type"], data=telem2.read_bytes(),
                    run_id=target_rid, origin="INGEST", actor="pi",
                ).artifact_ref
                with store.transaction(s.conn):
                    g_src = dict(s.conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (src_run_id,)).fetchone())
                    g_src["run_id"] = target_rid
                    g_src["status"] = "OPEN"
                    g_src["stop_decision_ref"] = None
                    g_src["stop_op_digest"] = None
                    g_src["materials_json"] = json.dumps([t_mat_0, t_mat_1])
                    gcols = list(g_src.keys())
                    s.conn.execute(f"INSERT INTO v6_goals({','.join(gcols)}) VALUES({','.join('?' for _ in gcols)})", [g_src[c] for c in gcols])
                    snap_seq = store.append_event(
                        s.conn, run_id=target_rid, kind="v6.goal.opened", actor="pi",
                        subject_kind="run", subject_id=target_rid, payload={"goal_version": 1},
                    )
                    # Post-cursor closed run (closed AFTER snap_seq -> must stay invisible at snap_seq!)
                    _clone_closed_run_as_sibling(
                        s.conn, src_run_id=src_run_id, new_run_id="r_future_close",
                        project_ref=proj_ref, step_param_tag="future",
                    )

                db_path = str(s.state / "gx.db")
                mat_refs = [t_mat_0, t_mat_1]

                # Run identical probe against frozen 9baf8ce1 AND Batch 1 on the exact same DB!
                probe = f"""
                import json, sqlite3
                from pathlib import Path
                from gx_core.p0 import harness_policy, v62_catalog, v6_recipes
                from gx_core.domain import ids
                from gx_core.persistence import store

                conn = store.open_store(Path({db_path!r}))
                try:
                    rid = {target_rid!r}
                    snap_seq = {snap_seq!r}
                    oldest_rid = {src_run_id!r}
                    mat_refs = {mat_refs!r}
                    meter_cap = {METER_CAP!r}
                    brief = {{
                        "run_id": rid, "scope": "run", "goal_version": 1,
                        "harness_policy": harness_policy.VERSION, "evidence_policy": "gx.evidence/2",
                        "snapshot_head_seq": snap_seq,
                        "materials": [
                            {{"role": "raw_telemetry_a", "artifact_ref": mat_refs[0]}},
                            {{"role": "raw_telemetry_b", "artifact_ref": mat_refs[1]}},
                        ],
                    }}
                    q_all = v62_catalog.query(
                        conn, rid, brief, {{"kind": "recipe", "limit": 40}},
                        can_instantiate_recipe=True, available_tools={{"gx_query_catalog", v6_recipes.INSTANTIATE}},
                    )
                    cand_items = [it for it in q_all["items"] if it.get("status") != "reference_only"]
                    cand_refs = [it["reference"] for it in cand_items]
                    all_raw = v6_recipes.visible_candidates(conn, rid, as_of_seq=snap_seq)
                    oldest_raw = next((c for c in all_raw if c.get("source_run") == oldest_rid), None)
                    if oldest_raw is not None:
                        oldest_ref = oldest_raw["reference"]
                        oldest_dig = oldest_raw["digest"]
                        has_oldest = oldest_ref in cand_refs
                        raw_in = oldest_raw["definition"].get("inputs") or ()
                        in_names = [inp["name"] if isinstance(inp, dict) else str(inp) for inp in (raw_in.keys() if isinstance(raw_in, dict) else raw_in)]
                    else:
                        oldest_ref = "PLACEHOLDER_OLDEST_REF"
                        oldest_dig = "PLACEHOLDER_OLDEST_DIG"
                        has_oldest = False
                        in_names = ["raw_telemetry", "raw_telemetry-2"]

                    exact_ok = False
                    exact_err = None
                    try:
                        det = v62_catalog.query(
                            conn, rid, brief, {{"kind": "recipe", "reference": oldest_ref}},
                            can_instantiate_recipe=True, available_tools={{"gx_query_catalog", v6_recipes.INSTANTIATE}},
                        )
                        exact_ok = det["reference"] == oldest_ref
                    except Exception as exc:
                        exact_err = type(exc).__name__

                    inst_ok = False
                    inst_ops = []
                    inst_err = None
                    try:
                        inst_inputs = {{nm: mat_refs[idx % len(mat_refs)] for idx, nm in enumerate(in_names)}}
                        ans = v6_recipes.instantiate(
                            conn, rid,
                            {{"recipe": oldest_ref, "digest": oldest_dig, "branch": "local:b_rec", "prefix": "rec",
                              "inputs": inst_inputs}},
                            visible_refs=mat_refs,
                            as_of_seq=snap_seq,
                        )
                        inst_ok = True
                        inst_ops = ans.get("ops") or []
                    except Exception as exc:
                        inst_err = f"{{type(exc).__name__}}:{{exc}}"

                    # Test decision_for on an unarchived staged definition (schema/4) for baseline vs Batch 1!
                    df_ok = False
                    df_err = None
                    if oldest_raw is not None:
                        staged_def = dict(oldest_raw["definition"])
                        staged_def["schema"] = "gx.research-recipe/4"
                        st0 = staged_def["steps"][0]["slot"]
                        staged_def["decision_points"] = [{{
                            "step": st0, "output": "telemetry_series.json",
                            "question": "Continue?", "actions": ["keep", "stop"],
                            "stop_condition": "Stop when complete.", "role": "run_lead", "event": "job_settled",
                        }}]
                        s_dig = ids.sha256_of_obj(staged_def)
                        s_op = {{"capability": meter_cap, "recipe_decision": {{"recipe": oldest_ref, "digest": s_dig, "step": st0}}}}
                        try:
                            if hasattr(v6_recipes, "ADOPTED_RECIPE_ARTIFACT_KIND"):
                                rd = v6_recipes.decision_for(conn, s_op, run_id=rid, candidate_definitions={{(oldest_ref, s_dig): staged_def}})
                            else:
                                rd = v6_recipes.decision_for(conn, s_op, run_id=rid)
                            df_ok = bool(rd and rd.get("step") == st0)
                        except Exception as exc:
                            df_err = f"{{type(exc).__name__}}:{{exc}}"
                            df_ok = False
                    else:
                        try:
                            v6_recipes.decision_for(conn, {{"capability": meter_cap, "recipe_decision": {{"recipe": oldest_ref, "digest": oldest_dig, "step": "s1"}}}}, run_id=rid)
                            df_ok = True
                        except Exception as exc:
                            df_err = f"{{type(exc).__name__}}:{{exc}}"
                            df_ok = False

                    src_runs = [c.get("source_run") for c in all_raw]
                    print(json.dumps({{
                        "total_visible": len(cand_refs),
                        "has_oldest": has_oldest,
                        "oldest_ref": oldest_ref,
                        "oldest_dig": oldest_dig,
                        "has_other_proj": "r_other_proj" in src_runs,
                        "has_future": "r_future_close" in src_runs,
                        "exact_ok": exact_ok,
                        "exact_err": exact_err,
                        "inst_ok": inst_ok,
                        "inst_step_count": len(inst_ops),
                        "inst_err": inst_err,
                        "df_ok": df_ok,
                        "df_err": df_err,
                        "cand_proj_ver": getattr(v6_recipes, "CANDIDATE_PROJECTION_VERSION", None),
                    }}))
                finally:
                    conn.close()
                """
                cand = _run_probe(REPO_ROOT, probe)
                probe_base = probe.replace(
                    '"PLACEHOLDER_OLDEST_REF"', repr(cand["oldest_ref"])
                ).replace(
                    '"PLACEHOLDER_OLDEST_DIG"', repr(cand["oldest_dig"])
                )
                base = _run_probe(self._baseline_product, probe_base)

                # Closed state (9baf8ce1) MUST reproduce 11th-run loss, false ScopeDenied, and unarchived failure:
                self.assertLessEqual(base["total_visible"], 8, f"9baf8ce1 capped visible candidates at 8: {base}")
                self.assertFalse(base["has_oldest"])
                self.assertFalse(base["exact_ok"])
                self.assertEqual(base["exact_err"], "ScopeDenied")
                self.assertFalse(base["inst_ok"])
                self.assertFalse(base["df_ok"])

                # Open state (Batch 1) MUST see all 11 pre-cursor same-project runs, exact-ref ok, instantiate ok!
                self.assertEqual(cand["total_visible"], 11, f"All 11 pre-cursor same-project runs visible: {cand}")
                self.assertTrue(cand["has_oldest"])
                self.assertFalse(cand["has_other_proj"])
                self.assertFalse(cand["has_future"])
                self.assertTrue(cand["exact_ok"])
                self.assertTrue(cand["inst_ok"])
                self.assertEqual(cand["inst_step_count"], 2)
                self.assertTrue(cand["df_ok"])
                self.assertEqual(cand["cand_proj_ver"], "gx.recipe_candidates/2")

        # Part 2: REAL unpatched Stage 4 end-to-end with REAL evidence_gate on a non-empty graph (version >= 3),
        # running BOTH producer AND gated consumer to SUCCEEDED + 5-hop readback + 2nd adoption reuse + call_id replay
        # + close/reopen + empty/corrupt definition_artifact_ref fail-closed + wrong producer_version on existing node rejected!
        # + Part 3: python_transform.scope_refs(through_event) including L2-only nested consultation exclusion!
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "s4"
            telem1 = _write_telemetry(Path(td) / "telemetry_s4_a.json", site_id="S3", m1=15.0)
            telem2 = _write_telemetry(Path(td) / "telemetry_s4_b.json", site_id="S4", m1=25.0)
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(telem1), "role": "raw_telemetry_a"},
                        {"path": str(telem2), "role": "raw_telemetry_b"},
                    ],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-s4-init")
                adopted_src = s.call(
                    s.lead, v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Seed 2-step gated telemetry template run",
                            "evidence_refs": [s.materials[0], s.materials[1]],
                            "ops": [
                                {**make_branch_op("b_tpl"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                                {"op": "add_node", "branch": "local:b_tpl", "node": "local:t1", "capability": METER_CAP,
                                 "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}], "parameters": {}, "question": "T1"},
                                {
                                    "op": "add_node", "branch": "local:b_tpl", "node": "local:t2", "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[1]}], "depends_on": ["local:t1"],
                                    "parameters": {}, "question": "T2",
                                    "evidence_gate": {
                                        "producer_node": "local:t1",
                                        "producer_version": 1,
                                        "output_name": "telemetry_series.json",
                                        "source_role": "raw_telemetry",
                                        "source_ref": s.materials[0],
                                        "pointer": "/timestamps_monotonic",
                                        "equals": True,
                                        "require_lead_review": False,
                                    },
                                },
                            ],
                        }
                    },
                    "dec-tpl",
                )
                self.assertEqual(s.settle(adopted_src["aliases"]["local:t1"])["status"], "SUCCEEDED")
                self.assertEqual(s.settle(adopted_src["aliases"]["local:t2"])["status"], "SUCCEEDED")
                proj_ref = s.conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                with store.transaction(s.conn):
                    _clone_closed_run_as_sibling(
                        s.conn, src_run_id=s.run_id, new_run_id="r_sibling_closed",
                        project_ref=proj_ref, step_param_tag=None,
                    )
                # Freeze a brand-new Lead wake task AFTER r_sibling_closed closed (bumps graph head to version 2!).
                trow_mid = s.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (s.run_id,),
                ).fetchone()
                lead_mid = s.bind(trow_mid["task_id"])
                s.call(
                    lead_mid, v6_native.DECIDE,
                    {"decision": {"rationale": "Advance graph head & wake cursor past sibling close.", "evidence_refs": [s.materials[0]], "ops": [make_branch_op("b_wake")]}},
                    "dec-wake-past-sib",
                )
                s.advance()
                trow = s.conn.execute(
                    "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (s.run_id,),
                ).fetchone()
                lead2 = s.bind(trow["task_id"])
                sdoc = json.loads(
                    s.conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (trow["context_ref"],)).fetchone()[0]
                )
                new_head = sdoc["snapshot_head_seq"]

                lead_tools = {t["name"] for t in v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=sdoc, conn=s.conn, run_id=s.run_id)}
                self.assertIn(v6_recipes.INSTANTIATE, lead_tools)

                # NO PATCHES: visible_candidates NATURALLY yields a real gx.research-recipe/4 staged candidate!
                cands = v6_recipes.visible_candidates(s.conn, s.run_id, as_of_seq=new_head)
                self.assertEqual(len(cands), 1)
                c0 = cands[0]
                self.assertEqual(c0["definition"]["schema"], "gx.research-recipe/4")
                self.assertEqual(s.conn.execute(f"SELECT count(*) FROM {recipe_archive.RECORDS}").fetchone()[0], 0)

                # Bind inputs dynamically from the real candidate definition
                raw_in = c0["definition"]["inputs"]
                in_names = list(raw_in.keys()) if isinstance(raw_in, dict) else [inp["name"] for inp in raw_in]
                self.assertEqual(len(in_names), 2)
                bindings = {in_names[0]: s.materials[0], in_names[1]: s.materials[1]}
                cur_graph_ver = s.conn.execute(
                    "SELECT MAX(version) FROM v6_graph_versions WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                self.assertGreaterEqual(cur_graph_ver, 2, "Target graph must be non-empty (version >= 2)")

                # Real native gx_instantiate_recipe call (NO patch.object!)
                inst = s.call(
                    lead2, v6_recipes.INSTANTIATE,
                    {"recipe": c0["reference"], "digest": c0["digest"], "branch": "local:s4_adopt",
                     "prefix": "s4", "inputs": bindings},
                    "inst-s4-real",
                )
                self.assertEqual(len(inst["ops"]), 2)
                for op in inst["ops"]:
                    self.assertEqual(set(op["recipe_decision"].keys()), {"recipe", "digest", "step"})
                self.assertEqual(inst["ops"][1]["evidence_gate"]["producer_version"], cur_graph_ver + 1)

                # 1) Verify rollback cleanup on simulated commit failure (temp file cleaned, 0 artifacts committed)
                lead_bind = s.roots._binding(lead2.thread)
                decision_payload = {
                    "rationale": "Adopt real unarchived gated staged candidate recipe on non-empty graph.",
                    "evidence_refs": [s.materials[0], s.materials[1]],
                    "ops": [
                        {**make_branch_op("s4_adopt"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                        *inst["ops"],
                    ],
                }
                prepared_fail = v6_decisions.prepare(
                    s.conn, run_id=s.run_id, task_id=lead_bind["task_id"], lease_id=lead_bind["lease_id"],
                    thread_id=lead2.thread, turn_id=lead2.turn, call_id="call_s4_fail",
                    decision=decision_payload,
                )
                self.assertEqual(len(prepared_fail.prepared_recipe_defs), 1, "2 steps of same recipe must stage ONLY 1 artifact")
                staged_path = Path(prepared_fail.prepared_recipe_defs[0][2].staged_path)
                self.assertTrue(staged_path.exists())
                with patch.object(v6_decisions, "_apply_ops", side_effect=RuntimeError("simulated commit abort")):
                    with self.assertRaises(RuntimeError):
                        with store.transaction(s.conn):
                            v6_decisions.commit(s.conn, prepared_fail)
                self.assertFalse(staged_path.exists())
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM artifacts WHERE run_id=? AND kind=?", (s.run_id, v6_recipes.ADOPTED_RECIPE_ARTIFACT_KIND)).fetchone()[0],
                    0,
                )

                # 2) Real native s.call(lead2, gx_decide_revision, ...) adoption + same call_id replay!
                commit_ans = s.call(lead2, v6_native.DECIDE, {"decision": decision_payload}, "call_s4_ok")
                self.assertEqual(commit_ans.get("task_status") or commit_ans.get("status"), "ACCEPTED")
                replay_ans = s.call(lead2, v6_native.DECIDE, {"decision": decision_payload}, "call_s4_ok")
                self.assertEqual(replay_ans["event_id"], commit_ans["event_id"])

                # 3) Run BOTH step 1 AND gated step 2 all the way to SUCCEEDED (proves Codex BLOCKER 1 fixed!)
                n_s4_1 = commit_ans["aliases"][inst["ops"][0]["node"]]
                n_s4_2 = commit_ans["aliases"][inst["ops"][1]["node"]]
                self.assertEqual(s.settle(n_s4_1)["status"], "SUCCEEDED")
                self.assertEqual(s.settle(n_s4_2)["status"], "SUCCEEDED")

                # 4) Verify ALL 5 HOPS (Claude Q3.2):
                # Hop 1: artifacts table has exactly 1 BACKEND adopted_recipe_definition matching digest
                art_rows = s.conn.execute(
                    "SELECT artifact_ref, sha256, origin FROM artifacts WHERE run_id=? AND kind=?",
                    (s.run_id, v6_recipes.ADOPTED_RECIPE_ARTIFACT_KIND),
                ).fetchall()
                self.assertEqual(len(art_rows), 1)
                art_ref = art_rows[0]["artifact_ref"]
                self.assertEqual(art_rows[0]["sha256"], c0["digest"])
                self.assertEqual(art_rows[0]["origin"], "BACKEND")

                # Hop 2: v6_graph_versions.graph_json carries definition_artifact_ref while public decision manifest does NOT
                g_row = s.conn.execute("SELECT graph_json, decision_ref FROM v6_graph_versions WHERE run_id=? ORDER BY version DESC LIMIT 1", (s.run_id,)).fetchone()
                g_doc = json.loads(g_row["graph_json"])
                pinned_nodes = [n for n in g_doc["nodes"].values() if isinstance(n.get("recipe_decision"), dict)]
                self.assertEqual(len(pinned_nodes), 2)
                for pn in pinned_nodes:
                    self.assertEqual(pn["recipe_decision"]["definition_artifact_ref"], art_ref)
                pub_dec_doc = ArtifactService(s.conn).read_json(g_row["decision_ref"])
                pub_ops = pub_dec_doc["ops"]
                self.assertTrue(any(isinstance(pop.get("recipe_decision"), dict) for pop in pub_ops))
                for pop in pub_ops:
                    if isinstance(pop.get("recipe_decision"), dict):
                        self.assertNotIn("definition_artifact_ref", pop["recipe_decision"])

                # Hop 3: v6_nodes.spec_json carries definition_artifact_ref on BOTH persisted nodes
                for nid in (n_s4_1, n_s4_2):
                    nspec = json.loads(s.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()[0])
                    self.assertEqual(nspec["recipe_decision"]["definition_artifact_ref"], art_ref)

                # Hop 4: 2nd adoption of SAME recipe under a different alias reuses the SAME artifact (count stays 1!)
                s.advance()
                trow_3 = s.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (s.run_id,),
                ).fetchone()
                lead3 = s.bind(trow_3["task_id"])
                inst2 = s.call(
                    lead3, v6_recipes.INSTANTIATE,
                    {"recipe": c0["reference"], "digest": c0["digest"], "branch": "local:s4_adopt2",
                     "prefix": "s4b", "inputs": bindings},
                    "inst-s4-second",
                )
                commit_ans2 = s.call(
                    lead3, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Second adoption reuses immutable run-pinned definition artifact.",
                        "evidence_refs": [s.materials[0], s.materials[1]],
                        "ops": [
                            {**make_branch_op("s4_adopt2"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                            *inst2["ops"],
                        ],
                    }},
                    "call_s4_second",
                )
                self.assertEqual(commit_ans2.get("task_status") or commit_ans2.get("status"), "ACCEPTED")
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM artifacts WHERE run_id=? AND kind=?", (s.run_id, v6_recipes.ADOPTED_RECIPE_ARTIFACT_KIND)).fetchone()[0],
                    1,
                    "Second adoption of same (run_id, digest) must reuse single pinned artifact",
                )
                # Settle the 2nd adoption's nodes too so a fresh Lead wake task opens cleanly
                self.assertEqual(s.settle(commit_ans2["aliases"][inst2["ops"][0]["node"]])["status"], "SUCCEEDED")
                self.assertEqual(s.settle(commit_ans2["aliases"][inst2["ops"][1]["node"]])["status"], "SUCCEEDED")
                # Explicit wrong producer_version referencing an EXISTING node must still be rejected!
                s.advance()
                trow_4 = s.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (s.run_id,),
                ).fetchone()
                lead4 = s.bind(trow_4["task_id"])
                with self.assertRaises(SchemaInvalid):
                    s.call(
                        lead4, v6_native.DECIDE,
                        {"decision": {
                            "rationale": "Bad explicit version against existing producer node.",
                            "evidence_refs": [s.materials[0], s.materials[1]],
                            "ops": [{
                                "op": "add_node",
                                "branch": commit_ans["aliases"]["local:s4_adopt"],
                                "node": "local:bad_ver_consumer",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": s.materials[1]}],
                                "depends_on": [n_s4_1],
                                "parameters": {},
                                "question": "Wrong version test",
                                "recipe_decision": inst["ops"][1]["recipe_decision"],
                                "evidence_gate": {
                                    "producer_node": n_s4_1,
                                    "producer_version": 999,
                                    "output_name": "telemetry_series.json",
                                    "source_role": "raw_telemetry",
                                    "source_ref": s.materials[0],
                                    "pointer": "/timestamps_monotonic",
                                    "equals": True,
                                    "require_lead_review": False,
                                },
                            }],
                        }},
                        "call_s4_bad_ver",
                    )

                # Hop 5: Close, reopen, post-auth-change historical read immunity + empty/corrupt fail-closed!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_goals SET capabilities_json='{}' WHERE run_id=?", (s.run_id,))
                    s.conn.execute("UPDATE v6_goals SET status='OPEN' WHERE run_id='r_sibling_closed'")
                with self.assertRaises(SchemaInvalid):
                    v6_recipes.decision_for(s.conn, {"capability": METER_CAP, "recipe_decision": inst["ops"][0]["recipe_decision"]}, run_id=s.run_id)
                db_path_s4 = s.state / "gx.db"
                reopened = store.open_store(db_path_s4)
                try:
                    hist_pt, hist_def = v6_recipes.decision_for(
                        reopened, pinned_nodes[0], historical_run_id=s.run_id, with_definition=True,
                    )
                    self.assertIsNone(hist_pt)  # gate-only gx.research-recipe/4 has no explicit decision_points
                    self.assertEqual(hist_def["schema"], "gx.research-recipe/4")
                    self.assertEqual(hist_def["reference"], c0["reference"])
                    self.assertEqual(ids.sha256_of_obj(hist_def), c0["digest"])
                    self.assertEqual(pinned_nodes[0]["recipe_decision"]["definition_artifact_ref"], art_ref)
                    # Empty definition_artifact_ref MUST fail closed (never fall back to recipe_archive.RECORDS!)
                    empty_marker_node = {
                        **pinned_nodes[0],
                        "recipe_decision": {**pinned_nodes[0]["recipe_decision"], "definition_artifact_ref": ""},
                    }
                    with self.assertRaises(SchemaInvalid) as err_empty_ref:
                        v6_recipes.decision_for(reopened, empty_marker_node, historical_run_id=s.run_id)
                    self.assertEqual(err_empty_ref.exception.details.get("reason"), "adopted_recipe_artifact_invalid_ref")
                finally:
                    reopened.close()

                # Corrupt pinned artifact -> fail closed!
                storage_file = ArtifactService(s.conn).path_of(art_ref)
                storage_file.write_bytes(b'{"corrupted": true}')
                with self.assertRaises(SchemaInvalid) as err_corrupt:
                    v6_recipes.decision_for(s.conn, pinned_nodes[0], historical_run_id=s.run_id)
                self.assertIn("corrupt", (str(err_corrupt.exception) + str(err_corrupt.exception.details)).lower())

                # Part 3: python_transform.scope_refs(through_event) enforces artifact.published & module release,
                # INCLUDING excluding L2 nested consultation reports (only delivered to parent L1, never released to Lead)
                # even when through_event=None (Codex BLOCKER 3)!
                svc = ArtifactService(s.conn)
                a_run_early = svc.publish_bytes(
                    namespace=f"{s.run_id}/xforms", rel_path="e1.json", kind="json_report",
                    data=b'{"v":1}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                a_mod_unrel = svc.publish_bytes(
                    namespace=f"{s.run_id}/xforms", rel_path="m1.json", kind="json_report",
                    data=b'{"v":2}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                a_l2_consult = svc.publish_bytes(
                    namespace=f"{s.run_id}/xforms", rel_path="m_l2.json", kind="json_report",
                    data=b'{"v":99}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                a_l0_consult = svc.publish_bytes(
                    namespace=f"{s.run_id}/xforms", rel_path="m_l0.json", kind="json_report",
                    data=b'{"v":42}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                from gx_core.p0 import module_hierarchy
                rep_art_l2 = svc.publish_bytes(
                    namespace=f"{s.run_id}/reports", rel_path="rep_l2.json", kind="module_report",
                    data=b'{"answer":"l2 nested"}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                rep_art_l0 = svc.publish_bytes(
                    namespace=f"{s.run_id}/reports", rel_path="rep_l0.json", kind="module_report",
                    data=b'{"answer":"l0 direct"}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                parent_tid = s.conn.execute(
                    "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (s.run_id,)
                ).fetchone()
                run_budget_ref = s.conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                with store.transaction(s.conn):
                    # Seed L1 parent, L2 nested ordinary consultation (reported ONLY to L1), and L0 ordinary consultation
                    l1_mid = "mod_l1_parent"
                    l2_mid = "mod_l2_nested"
                    l0_mid = "mod_l0_direct"
                    for mid, scope_name, parent_mid, depth, mrole, ckind in (
                        (l1_mid, f"module:{l1_mid}", None, 1, module_hierarchy.ROLE_STAGE_LEAD, None),
                        (l2_mid, f"module:{l2_mid}", l1_mid, 2, module_hierarchy.ROLE_CONSULTATION_WORKER, module_hierarchy.CONSULTATION_ORDINARY),
                        (l0_mid, f"module:{l0_mid}", None, 1, module_hierarchy.ROLE_CONSULTATION_WORKER, module_hierarchy.CONSULTATION_ORDINARY),
                    ):
                        s.conn.execute(
                            "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                            "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,"
                            "open_key,request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                            "VALUES(?,?,?,?,?,'1',1,1,'f','e','COMPLETE',?,?,?,?,?,'{}',?,'{}','{}','{}')",
                            (mid, s.run_id, scope_name, f"br_{mid}", "ad_hoc", parent_tid["task_id"], parent_tid["context_ref"],
                             f"open_{mid}", "a" * 64, "{}", run_budget_ref),
                        )
                        module_hierarchy.record_hierarchy(
                            s.conn,
                            module_instance_id=mid,
                            run_id=s.run_id,
                            parent_module_instance_id=parent_mid,
                            parent_scope=(f"module:{parent_mid}" if parent_mid else "run"),
                            depth=depth,
                            module_role=mrole,
                            consultation_kind=ckind,
                        )
                    ev_l2_rep = store.append_event(
                        s.conn, run_id=s.run_id, kind="v62.module.reported", actor="t",
                        subject_kind="module", subject_id=l2_mid, payload={"module_instance_id": l2_mid},
                    )
                    ev_l0_rep = store.append_event(
                        s.conn, run_id=s.run_id, kind="v62.module.reported", actor="t",
                        subject_kind="module", subject_id=l0_mid, payload={"module_instance_id": l0_mid},
                    )
                    for mid, ev_rep, rref in ((l2_mid, ev_l2_rep, rep_art_l2), (l0_mid, ev_l0_rep, rep_art_l0)):
                        s.conn.execute(
                            "INSERT INTO v62_module_reports(module_instance_id,run_id,version,report_ref,operation_key,request_sha256,receipt_json) "
                            "VALUES(?,?,1,?,?,?,?)",
                            (mid, s.run_id, rref, f"rep_{mid}", "b" * 64, json.dumps({"event_id": ev_rep, "module_instance_id": mid})),
                        )
                    for xid, sc, aref, ok, fname in (
                        ("xf_1", "run", a_run_early, "ok1", "e1.json"),
                        ("xf_2", "module:m_unrel", a_mod_unrel, "ok2", "m1.json"),
                        ("xf_l2", f"module:{l2_mid}", a_l2_consult, "ok_l2", "m_l2.json"),
                        ("xf_l0", f"module:{l0_mid}", a_l0_consult, "ok_l0", "m_l0.json"),
                    ):
                        s.conn.execute(
                            "INSERT INTO p0_derived_transforms(transform_id,run_id,scope,task_id,thread_id,turn_id,call_id,"
                            "operation_key,artifact_ref,artifact_sha256,parent_refs_json,parent_sha256s_json,script_sha256,"
                            "output_filename,media_type,bytes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (xid, s.run_id, sc, "tk", "th", "tu", xid, ok, aref, "a" * 64, "[]", "[]", "1" * 64, fname, "application/json", 7, "2026-12-17T00:00:00Z"),
                        )
                    cutoff_ev = store.append_event(s.conn, run_id=s.run_id, kind="v6.test.cutoff", actor="t", subject_kind="run", subject_id=s.run_id, payload={})
                a_run_late = svc.publish_bytes(
                    namespace=f"{s.run_id}/xforms", rel_path="e2.json", kind="json_report",
                    data=b'{"v":3}', run_id=s.run_id, origin="BACKEND", actor="t",
                ).artifact_ref
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_derived_transforms(transform_id,run_id,scope,task_id,thread_id,turn_id,call_id,"
                        "operation_key,artifact_ref,artifact_sha256,parent_refs_json,parent_sha256s_json,script_sha256,"
                        "output_filename,media_type,bytes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("xf_3", s.run_id, "run", "tk", "th", "tu", "c3", "ok3", a_run_late, "c" * 64, "[]", "[]", "3" * 64, "e2.json", "application/json", 7, "2026-12-17T00:00:00Z"),
                    )
                refs_at_cutoff = python_transform.scope_refs(s.conn, s.run_id, "run", through_event=cutoff_ev)
                self.assertIn(a_run_early, refs_at_cutoff)
                self.assertIn(a_l0_consult, refs_at_cutoff, "Direct L0 inline consultation must be visible to Lead")
                self.assertNotIn(a_l2_consult, refs_at_cutoff, "Nested L2 consultation must stay invisible to Lead")
                self.assertNotIn(a_run_late, refs_at_cutoff)
                self.assertNotIn(a_mod_unrel, refs_at_cutoff)
                refs_same_turn = python_transform.scope_refs(s.conn, s.run_id, "run", through_event=None)
                self.assertIn(a_run_early, refs_same_turn)
                self.assertIn(a_run_late, refs_same_turn)
                self.assertIn(a_l0_consult, refs_same_turn)
                self.assertNotIn(a_l2_consult, refs_same_turn, "Nested L2 consultation must NOT leak into through_event=None!")

        # Part 4 (Codex R02 BLOCKER 1): Single-slot cross-step material binding consistency!
        # Source gated recipe uses ONE named slot (`raw_telemetry`) across BOTH step 1 & step 2 (with independent_repeat on step 2).
        # - Negative control: swapping step 2 to S4 while keeping recipe_decision MUST be rejected pre-adoption!
        # - Positive control: S3 -> S3 MUST succeed end-to-end!
        # - Independent 2nd instance: S4 -> S4 MUST succeed (never globally locked by digest)!
        with tempfile.TemporaryDirectory() as td_slot:
            work_sl = Path(td_slot) / "slot_consistency"
            t_s3 = _write_telemetry(Path(td_slot) / "s3.json", site_id="S3", m1=12.0)
            t_s4 = _write_telemetry(Path(td_slot) / "s4.json", site_id="S4", m1=22.0)
            with ResearchStudy(
                work_sl,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(t_s3), "role": "raw_telemetry_s3"},
                        {"path": str(t_s4), "role": "raw_telemetry_s4"},
                    ],
                },
            ) as sl:
                sl.call(sl.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-sl-init")
                src_sl = sl.call(
                    sl.lead, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Seed single-slot 2-step gated telemetry recipe.",
                        "evidence_refs": [sl.materials[0]],
                        "ops": [
                            {**make_branch_op("b_sl_src"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                            {"op": "add_node", "branch": "local:b_sl_src", "node": "local:u1", "capability": METER_CAP,
                             "inputs": [{"role": "raw_telemetry", "ref": sl.materials[0]}], "parameters": {}, "question": "U1"},
                            {
                                "op": "add_node", "branch": "local:b_sl_src", "node": "local:u2", "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": sl.materials[0]}], "depends_on": ["local:u1"],
                                "independent_repeat": True, "parameters": {}, "question": "U2 repeat",
                                "evidence_gate": {
                                    "producer_node": "local:u1", "producer_version": 1,
                                    "output_name": "telemetry_series.json", "source_role": "raw_telemetry",
                                    "source_ref": sl.materials[0], "pointer": "/timestamps_monotonic",
                                    "equals": True, "require_lead_review": False,
                                },
                            },
                        ],
                    }},
                    "dec-sl-src",
                )
                self.assertEqual(sl.settle(src_sl["aliases"]["local:u1"])["status"], "SUCCEEDED")
                self.assertEqual(sl.settle(src_sl["aliases"]["local:u2"])["status"], "SUCCEEDED")
                proj_sl = sl.conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (sl.run_id,)).fetchone()[0]
                with store.transaction(sl.conn):
                    _clone_closed_run_as_sibling(
                        sl.conn, src_run_id=sl.run_id, new_run_id="r_sl_sibling_closed",
                        project_ref=proj_sl, step_param_tag=None,
                    )
                t_sl_mid = sl.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (sl.run_id,),
                ).fetchone()
                sl_mid = sl.bind(t_sl_mid["task_id"])
                sl.call(
                    sl_mid, v6_native.DECIDE,
                    {"decision": {"rationale": "Advance past closed sibling.", "evidence_refs": [sl.materials[0]], "ops": [make_branch_op("b_sl_wake")]}},
                    "dec-sl-wake",
                )
                sl.advance()
                t_sl2 = sl.conn.execute(
                    "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (sl.run_id,),
                ).fetchone()
                sl_lead2 = sl.bind(t_sl2["task_id"])
                sl_sdoc = json.loads(
                    sl.conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (t_sl2["context_ref"],)).fetchone()[0]
                )
                sl_cands = v6_recipes.visible_candidates(sl.conn, sl.run_id, as_of_seq=sl_sdoc["snapshot_head_seq"])
                self.assertEqual(len(sl_cands), 1)
                sl_c0 = sl_cands[0]
                self.assertEqual(sl_c0["definition"]["schema"], "gx.research-recipe/4")
                sl_raw_in = sl_c0["definition"]["inputs"]
                sl_in_names = list(sl_raw_in.keys()) if isinstance(sl_raw_in, dict) else [inp["name"] for inp in sl_raw_in]
                self.assertEqual(len(sl_in_names), 1, f"Expected single named slot: {sl_in_names}")
                slot_key = sl_in_names[0]

                sl_inst = sl.call(
                    sl_lead2, v6_recipes.INSTANTIATE,
                    {"recipe": sl_c0["reference"], "digest": sl_c0["digest"], "branch": "local:sl_adopt_pos",
                     "prefix": "slp", "inputs": {slot_key: sl.materials[0]}},
                    "inst-sl-s3",
                )
                # Negative control: mutate step 2 input to S4 while preserving recipe_decision -> MUST REJECT!
                bad_ops = deepcopy(sl_inst["ops"])
                bad_ops[-1]["inputs"][0]["ref"] = sl.materials[1]
                with self.assertRaises(SchemaInvalid) as err_slot_conflict:
                    sl.call(
                        sl_lead2, v6_native.DECIDE,
                        {"decision": {
                            "rationale": "Tamper step 2 input of single-slot recipe to S4.",
                            "evidence_refs": [sl.materials[0], sl.materials[1]],
                            "ops": [
                                {**make_branch_op("sl_adopt_pos"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                                *bad_ops,
                            ],
                        }},
                        "dec-sl-tamper-s4",
                    )
                self.assertEqual(err_slot_conflict.exception.details.get("reason"), "recipe_slot_binding_conflict")
                self.assertEqual(err_slot_conflict.exception.details.get("slot"), slot_key)

                # Positive control: consistent S3 -> S3 adopts & settles BOTH steps SUCCEEDED!
                pos_ans = sl.call(
                    sl_lead2, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Adopt consistent single-slot recipe on S3.",
                        "evidence_refs": [sl.materials[0]],
                        "ops": [
                            {**make_branch_op("sl_adopt_pos"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                            *sl_inst["ops"],
                        ],
                    }},
                    "dec-sl-pos-s3",
                )
                self.assertEqual(pos_ans.get("task_status") or pos_ans.get("status"), "ACCEPTED")
                self.assertEqual(sl.settle(pos_ans["aliases"][sl_inst["ops"][0]["node"]])["status"], "SUCCEEDED")
                self.assertEqual(sl.settle(pos_ans["aliases"][sl_inst["ops"][1]["node"]])["status"], "SUCCEEDED")

                # Independent 2nd instance: rebind BOTH steps consistently to S4 -> MUST SUCCEED!
                sl.advance()
                t_sl3 = sl.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (sl.run_id,),
                ).fetchone()
                sl_lead3 = sl.bind(t_sl3["task_id"])
                sl_inst_s4 = sl.call(
                    sl_lead3, v6_recipes.INSTANTIATE,
                    {"recipe": sl_c0["reference"], "digest": sl_c0["digest"], "branch": "local:sl_adopt_s4",
                     "prefix": "sls4", "inputs": {slot_key: sl.materials[1]}},
                    "inst-sl-s4",
                )
                s4_ans = sl.call(
                    sl_lead3, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Independent 2nd instance consistently bound to S4.",
                        "evidence_refs": [sl.materials[1]],
                        "ops": [
                            {**make_branch_op("sl_adopt_s4"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}},
                            *sl_inst_s4["ops"],
                        ],
                    }},
                    "dec-sl-pos-s4",
                )
                self.assertEqual(s4_ans.get("task_status") or s4_ans.get("status"), "ACCEPTED")
                self.assertEqual(sl.settle(s4_ans["aliases"][sl_inst_s4["ops"][0]["node"]])["status"], "SUCCEEDED")
                self.assertEqual(sl.settle(s4_ans["aliases"][sl_inst_s4["ops"][1]["node"]])["status"], "SUCCEEDED")

        # Part 5 (Codex Impl R01 §1): Forked DAG sibling slot consistency (`A(S3) -> B(S4), A(S3) -> C(S4)`):
        # - Positive fork (A=S3, B=S4, C=S4) -> 3/3 SUCCEEDED!
        # - Negative fork (A=S3, B=S4, C=S3) -> rejected pre-adoption in BOTH [A,B,C] and [A,C,B] orders!
        # - Cross-decision split append ({A(S3), B(S4)} committed first, then {C(S3)} appended) -> rejected!
        # - Explicit adaptation (omit recipe_decision on C) -> ACCEPTED!
        with tempfile.TemporaryDirectory() as td_fk:
            work_fk = Path(td_fk) / "fork_consistency"
            fk_s3 = _write_telemetry(Path(td_fk) / "fk_s3.json", site_id="S3", m1=12.0)
            fk_s4 = _write_telemetry(Path(td_fk) / "fk_s4.json", site_id="S4", m1=22.0)
            with ResearchStudy(
                work_fk,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(fk_s3), "role": "raw_telemetry_s3"},
                        {"path": str(fk_s4), "role": "raw_telemetry_s4"},
                    ],
                },
            ) as fk:
                fk.call(fk.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-fk-init")
                gate_tpl = {
                    "producer_node": "local:a1", "producer_version": 1,
                    "output_name": "telemetry_series.json", "source_role": "raw_telemetry",
                    "source_ref": fk.materials[0], "pointer": "/timestamps_monotonic",
                    "equals": True, "require_lead_review": False,
                }
                src_fk = fk.call(
                    fk.lead, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Seed forked 3-step gated telemetry DAG (A->B, A->C sharing slot 2).",
                        "evidence_refs": [fk.materials[0], fk.materials[1]],
                        "ops": [
                            {**make_branch_op("b_fk_src"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}},
                            {"op": "add_node", "branch": "local:b_fk_src", "node": "local:a1", "capability": METER_CAP,
                             "inputs": [{"role": "raw_telemetry", "ref": fk.materials[0]}], "parameters": {}, "question": "A"},
                            {"op": "add_node", "branch": "local:b_fk_src", "node": "local:b1", "capability": METER_CAP,
                             "inputs": [{"role": "raw_telemetry", "ref": fk.materials[1]}], "depends_on": ["local:a1"],
                             "independent_repeat": True, "parameters": {}, "question": "B", "evidence_gate": dict(gate_tpl)},
                            {"op": "add_node", "branch": "local:b_fk_src", "node": "local:c1", "capability": METER_CAP,
                             "inputs": [{"role": "raw_telemetry", "ref": fk.materials[1]}], "depends_on": ["local:a1"],
                             "independent_repeat": True, "parameters": {}, "question": "C", "evidence_gate": dict(gate_tpl)},
                        ],
                    }},
                    "dec-fk-src",
                )
                for k_al in ("local:a1", "local:b1", "local:c1"):
                    self.assertEqual(fk.settle(src_fk["aliases"][k_al])["status"], "SUCCEEDED")
                proj_fk = fk.conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (fk.run_id,)).fetchone()[0]
                with store.transaction(fk.conn):
                    _clone_closed_run_as_sibling(
                        fk.conn, src_run_id=fk.run_id, new_run_id="r_fk_sibling_closed",
                        project_ref=proj_fk, step_param_tag=None,
                    )
                t_fk_mid = fk.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (fk.run_id,),
                ).fetchone()
                fk_mid = fk.bind(t_fk_mid["task_id"])
                fk.call(
                    fk_mid, v6_native.DECIDE,
                    {"decision": {"rationale": "Advance past closed fork sibling.", "evidence_refs": [fk.materials[0]], "ops": [make_branch_op("b_fk_wake")]}},
                    "dec-fk-wake",
                )
                fk.advance()
                t_fk2 = fk.conn.execute(
                    "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (fk.run_id,),
                ).fetchone()
                fk_lead2 = fk.bind(t_fk2["task_id"])
                fk_sdoc = json.loads(
                    fk.conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (t_fk2["context_ref"],)).fetchone()[0]
                )
                fk_cands = v6_recipes.visible_candidates(fk.conn, fk.run_id, as_of_seq=fk_sdoc["snapshot_head_seq"])
                self.assertEqual(len(fk_cands), 1)
                fk_c0 = fk_cands[0]
                self.assertEqual(fk_c0["definition"]["schema"], "gx.research-recipe/4")
                fk_raw_in = fk_c0["definition"]["inputs"]
                fk_in_names = list(fk_raw_in.keys()) if isinstance(fk_raw_in, dict) else [inp["name"] for inp in fk_raw_in]
                self.assertEqual(len(fk_in_names), 2, f"Expected 2 named slots (A slot + shared B/C slot): {fk_in_names}")
                fk_bindings = {fk_in_names[0]: fk.materials[0], fk_in_names[1]: fk.materials[1]}

                fk_inst = fk.call(
                    fk_lead2, v6_recipes.INSTANTIATE,
                    {"recipe": fk_c0["reference"], "digest": fk_c0["digest"], "branch": "local:fk_br",
                     "prefix": "fkp", "inputs": fk_bindings},
                    "inst-fk-preview",
                )
                self.assertEqual(len(fk_inst["ops"]), 3)

                # Negative 1: A=S3, B=S4, C=S3 (order [A, B, C]) -> REJECTED pre-adoption!
                bad_abc = deepcopy(fk_inst["ops"])
                bad_abc[2]["inputs"][0]["ref"] = fk.materials[0]
                with self.assertRaises(SchemaInvalid) as err_fk1:
                    fk.call(
                        fk_lead2, v6_native.DECIDE,
                        {"decision": {
                            "rationale": "Fork sibling conflict [A,B,C].",
                            "evidence_refs": [fk.materials[0], fk.materials[1]],
                            "ops": [{**make_branch_op("fk_br"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}}, *bad_abc],
                        }},
                        "dec-fk-bad-abc",
                    )
                self.assertEqual(err_fk1.exception.details.get("reason"), "recipe_slot_binding_conflict")
                self.assertEqual(err_fk1.exception.details.get("slot"), fk_in_names[1])

                # Negative 2: swapped sibling order [A, C, B] -> ALSO REJECTED pre-adoption!
                bad_acb = [bad_abc[0], bad_abc[2], bad_abc[1]]
                with self.assertRaises(SchemaInvalid) as err_fk2:
                    fk.call(
                        fk_lead2, v6_native.DECIDE,
                        {"decision": {
                            "rationale": "Fork sibling conflict swapped [A,C,B].",
                            "evidence_refs": [fk.materials[0], fk.materials[1]],
                            "ops": [{**make_branch_op("fk_br"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}}, *bad_acb],
                        }},
                        "dec-fk-bad-acb",
                    )
                self.assertEqual(err_fk2.exception.details.get("reason"), "recipe_slot_binding_conflict")

                # Positive fork: unmodified preview (A=S3, B=S4, C=S4) -> ACCEPTED & 3/3 SUCCEEDED!
                fk_pos = fk.call(
                    fk_lead2, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Valid forked adoption A=S3, B=S4, C=S4.",
                        "evidence_refs": [fk.materials[0], fk.materials[1]],
                        "ops": [{**make_branch_op("fk_br"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}}, *fk_inst["ops"]],
                    }},
                    "dec-fk-pos",
                )
                self.assertEqual(fk_pos.get("task_status") or fk_pos.get("status"), "ACCEPTED")
                for op in fk_inst["ops"]:
                    self.assertEqual(fk.settle(fk_pos["aliases"][op["node"]])["status"], "SUCCEEDED")

                # Cross-decision split append: Decision 1 adopts {A(S3), B(S4)}; Decision 2 tries appending C(S3)
                # depending on existing A -> MUST REJECT! Explicit adaptation (no recipe_decision) -> ACCEPTED!
                fk.advance()
                t_fk3 = fk.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (fk.run_id,),
                ).fetchone()
                fk_lead3 = fk.bind(t_fk3["task_id"])
                fk_inst_sp = fk.call(
                    fk_lead3, v6_recipes.INSTANTIATE,
                    {"recipe": fk_c0["reference"], "digest": fk_c0["digest"], "branch": "local:fk_split",
                     "prefix": "fksp", "inputs": fk_bindings},
                    "inst-fk-split",
                )
                sp1 = fk.call(
                    fk_lead3, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Split adoption part 1: A and B only.",
                        "evidence_refs": [fk.materials[0], fk.materials[1]],
                        "ops": [
                            {**make_branch_op("fk_split"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}},
                            fk_inst_sp["ops"][0],
                            fk_inst_sp["ops"][1],
                        ],
                    }},
                    "dec-fk-split-1",
                )
                self.assertEqual(sp1.get("task_status") or sp1.get("status"), "ACCEPTED")
                a_real_id = sp1["aliases"][fk_inst_sp["ops"][0]["node"]]
                split_br_id = sp1["aliases"]["local:fk_split"]
                self.assertEqual(fk.settle(a_real_id)["status"], "SUCCEEDED")
                self.assertEqual(fk.settle(sp1["aliases"][fk_inst_sp["ops"][1]["node"]])["status"], "SUCCEEDED")

                fk.advance()
                t_fk4 = fk.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (fk.run_id,),
                ).fetchone()
                fk_lead4 = fk.bind(t_fk4["task_id"])
                a_ver = fk.conn.execute("SELECT version FROM v6_nodes WHERE node_id=?", (a_real_id,)).fetchone()[0]
                c_tampered = deepcopy(fk_inst_sp["ops"][2])
                c_tampered["branch"] = split_br_id
                c_tampered["depends_on"] = [a_real_id]
                c_tampered["evidence_gate"]["producer_node"] = a_real_id
                c_tampered["evidence_gate"]["producer_version"] = a_ver
                c_tampered["inputs"][0]["ref"] = fk.materials[0]  # conflicts with existing sibling B's S4!
                with self.assertRaises(SchemaInvalid) as err_sp:
                    fk.call(
                        fk_lead4, v6_native.DECIDE,
                        {"decision": {
                            "rationale": "Append conflicting sibling C(S3) to existing {A, B(S4)} instance.",
                            "evidence_refs": [fk.materials[0], fk.materials[1]],
                            "ops": [c_tampered],
                        }},
                        "dec-fk-split-bad-c",
                    )
                self.assertEqual(err_sp.exception.details.get("reason"), "recipe_slot_binding_conflict")

                # Removing recipe_decision (explicit adaptation) succeeds cleanly!
                c_adapted = deepcopy(c_tampered)
                c_adapted.pop("recipe_decision", None)
                c_adapted["node"] = "local:c_adapted"
                ad_ans = fk.call(
                    fk_lead4, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Explicitly adapt C to S3 without claiming strict recipe reuse.",
                        "evidence_refs": [fk.materials[0], fk.materials[1]],
                        "ops": [c_adapted],
                    }},
                    "dec-fk-split-adapted-c",
                )
                self.assertEqual(ad_ans.get("task_status") or ad_ans.get("status"), "ACCEPTED")
                self.assertEqual(fk.settle(ad_ans["aliases"]["local:c_adapted"])["status"], "SUCCEEDED")

    # ------------------------------------------------------------------ B1 (L3.1)
    def test_05_b1_lazy_sci_verification_36pair_ratchet_and_recoverable_publish(self):
        """L3.1 / B1: same-harness gx_struct_math block, 36-pair full-AST + domain-literal ratchet, recoverable --write-index."""
        probe = r"""
        import json, sys, tempfile
        from pathlib import Path

        class BlockStructMath:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "gx_struct_math" or fullname.startswith("gx_struct_math."):
                    raise ModuleNotFoundError(f"Blocked optional bio package: {fullname}")
                return None

        sys.meta_path.insert(0, BlockStructMath())
        out = {}
        try:
            from gx_core.p0 import sci_verification
            out["imported"] = True
            v = sci_verification.settlement_verifier()
            out["verifier_created"] = True
            with tempfile.TemporaryDirectory() as td:
                import hashlib
                f_cpu = Path(td) / "result.json"
                f_cpu.write_bytes(b'{"ok": true}')
                sha_cpu = hashlib.sha256(f_cpu.read_bytes()).hexdigest()
                r_cpu = v.assess(
                    conn=None, run_id="r1", job_id="j1",
                    capability="fixture-grid@1",
                    staged_files={"result.json": (f_cpu, sha_cpu)},
                    admission={"capability_version": "fixture-grid@1"},
                    raw_outputs=[{"name": "result.json", "artifact_kind": "json_report"}],
                    documents_out={},
                    manifest_doc=None,
                )
                out["cpu_result_type"] = type(r_cpu).__name__
                out["struct_math_loaded_after_cpu"] = any(m == "gx_struct_math" or m.startswith("gx_struct_math.") for m in sys.modules)
                f_cif = Path(td) / "complex.cif"
                f_cif.write_bytes(b"data_test\n")
                sha_cif = hashlib.sha256(f_cif.read_bytes()).hexdigest()
                r_struct = v.assess(
                    conn=None, run_id="r1", job_id="j2",
                    capability="eval-macrocycle-af2-cyclic-refold@1",
                    staged_files={"complex.cif": (f_cif, sha_cif)},
                    admission={"capability_version": "eval-macrocycle-af2-cyclic-refold@1"},
                    raw_outputs=[{"name": "complex.cif", "artifact_kind": "mmcif_structure"}],
                    documents_out={},
                    manifest_doc=None,
                )
                out["struct_result_type"] = type(r_struct).__name__
                out["struct_verdict"] = (getattr(r_struct, "document", None) or {}).get("overall_scientific_verdict")
        except Exception as exc:
            out["imported"] = out.get("imported", False)
            out["error"] = f"{type(exc).__name__}:{exc}"
        print(json.dumps(out))
        """
        base = _run_probe(self._baseline_product, probe)
        cand = _run_probe(REPO_ROOT, probe)

        self.assertFalse(base["imported"], f"9baf8ce1 must fail eagerly importing gx_struct_math: {base}")
        self.assertIn("ModuleNotFoundError", base.get("error", ""))

        self.assertTrue(cand["imported"], f"Batch 1 probe error: {cand}")
        self.assertTrue(cand["verifier_created"])
        self.assertEqual(cand["cpu_result_type"], "NotApplicable", f"Batch 1 probe output: {cand}")
        self.assertFalse(cand["struct_math_loaded_after_cpu"])
        self.assertEqual(cand["struct_result_type"], "Receipt")
        self.assertEqual(cand["struct_verdict"], "UNASSESSED")

        # 1b) Full real plain-CPU Job settlement with gx_struct_math blocked (Codex §5 T05)
        #     + pinned literal constant check (Claude Q4.2)
        from gx_core.p0 import sci_verification as host_sci_ver
        self.assertEqual(host_sci_ver._LEGACY_OPERATOR_VERSION, "gx_struct_math/1.1.0")
        cpu_job_probe = r"""
        import json, sys, tempfile
        from pathlib import Path
        class BlockStructMath:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "gx_struct_math" or fullname.startswith("gx_struct_math."):
                    raise ModuleNotFoundError(f"Blocked optional bio package: {fullname}")
                return None
        sys.meta_path.insert(0, BlockStructMath())
        from acceptance.harness_refactor.modules.research_study import ResearchStudy
        from acceptance.v62a.interleavings_fixture import branch as make_branch_op
        from gx_core.capabilities import shipped
        from gx_core.p0 import v62_native, v6_native
        with tempfile.TemporaryDirectory() as td:
            grid = Path(td) / "grid.json"
            grid.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True,
                "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "c1", "x": 1}],
            }), encoding="utf-8")
            with ResearchStudy(
                Path(td) / "cpu_job",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-cpu-job")
                dec = s.call(
                    s.lead, v6_native.DECIDE,
                    {"decision": {
                        "rationale": "Run full plain CPU job without gx_struct_math.",
                        "evidence_refs": [s.materials[0]],
                        "ops": [
                            {**make_branch_op("b_cpu"), "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                            {"op": "add_node", "branch": "local:b_cpu", "node": "local:n_cpu",
                             "capability": shipped.GRID,
                             "inputs": [{"role": "grid", "ref": s.materials[0]}],
                             "parameters": {"operation": "direct"}, "question": "Plain CPU job"},
                        ],
                    }},
                    "dec-cpu-job",
                )
                settled = s.settle(dec["aliases"]["local:n_cpu"])
                print(json.dumps({
                    "status": settled["status"],
                    "struct_math_loaded": any(m == "gx_struct_math" or m.startswith("gx_struct_math.") for m in sys.modules),
                }))
        """
        cpu_job_res = _run_probe(REPO_ROOT, cpu_job_probe)
        self.assertEqual(cpu_job_res["status"], "SUCCEEDED")
        self.assertFalse(cpu_job_res["struct_math_loaded"])

        # 2) Full-AST 36-pair (source_module, target_module) ratchet + sci_verification zero top-level import
        #    + known conditional domain-literal ratchet across ALL gx_core/*.py files
        core_root = HARNESS_ROOT / "gx_core"
        actual_pairs: set[tuple[str, str]] = set()
        actual_cond_lits: set[tuple[str, str]] = set()
        sci_top_level_struct_math: list[int] = []

        for py in sorted(core_root.rglob("*.py")):
            rel = py.relative_to(core_root).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            if rel == "p0/sci_verification.py":
                for stmt in tree.body:
                    if isinstance(stmt, ast.Import):
                        for al in stmt.names:
                            if al.name == "gx_struct_math" or al.name.startswith("gx_struct_math."):
                                sci_top_level_struct_math.append(stmt.lineno)
                    elif isinstance(stmt, ast.ImportFrom):
                        mod = stmt.module or ""
                        if mod == "gx_struct_math" or mod.startswith("gx_struct_math."):
                            sci_top_level_struct_math.append(stmt.lineno)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for al in node.names:
                        n = al.name
                        if n == "adapters" or n.startswith("adapters.") or n.startswith("gx_struct_math") or n.startswith("gx_bio_entity"):
                            actual_pairs.add((rel, n))
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    for al in node.names:
                        full = f"{mod}.{al.name}" if mod else al.name
                        if mod.startswith("adapters") or mod.startswith("gx_struct_math") or mod.startswith("gx_bio_entity") or al.name in ("adapters", "gx_struct_math", "gx_bio_entity"):
                            target = mod if (mod.startswith("adapters") or mod.startswith("gx_struct_math") or mod.startswith("gx_bio_entity")) else full
                            actual_pairs.add((rel, target))
                elif isinstance(node, (ast.If, ast.IfExp)):
                    test_src = ast.unparse(node.test)
                    for lit in KNOWN_DOMAIN_LITERALS:
                        if lit in test_src:
                            actual_cond_lits.add((rel, lit))

        new_pairs = sorted(actual_pairs - FROZEN_36_CORE_PAIRS)
        self.assertEqual(new_pairs, [], f"New adapters/gx_struct_math/gx_bio_entity core import pairs introduced: {new_pairs}")
        self.assertEqual(sci_top_level_struct_math, [], f"sci_verification.py must have 0 top-level gx_struct_math imports: {sci_top_level_struct_math}")
        new_cond_lits = sorted(actual_cond_lits - FROZEN_8_COND_LITERALS)
        self.assertEqual(new_cond_lits, [], f"New known domain literals in gx_core conditionals: {new_cond_lits}")

        # 3) Recoverable one-command publish using REAL unmocked static_catalog_index.write_index!
        #    Covers: (a) build_index OSError, (b) mid-write pin OSError, (c) readback failure,
        #    (d) single-lock _install_and_publish retaining inert package dir on rollback, and (e) success!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            inst_root = root / "plugins" / "installed"
            inst_root.mkdir(parents=True)
            wf_file = cfg_dir / "workflow_packages.json"
            idx_file = cfg_dir / "static_catalog_index.json"
            wf_file.write_text(json.dumps({"plugins": [], "archived_plugins": []}, indent=2) + "\n", encoding="utf-8")

            from gx_core.plugins import catalog_invariants, static_catalog_index

            # Establish a real initial static_catalog_index.json + matching pin via REAL write_index!
            old_doc = {"schema": static_catalog_index.SCHEMA_VERSION, "invalidation_key": "k_old", "plugins": []}
            static_catalog_index.write_index(old_doc, config_dir=cfg_dir)
            orig_wf_bytes = wf_file.read_bytes()
            orig_idx_bytes = idx_file.read_bytes()
            orig_pin = json.loads(orig_wf_bytes)[static_catalog_index.RELEASE_PIN_KEY]
            self.assertEqual(orig_pin["sha256"], hashlib.sha256(orig_idx_bytes).hexdigest())

            # 3a) build_index raises OSError -> BOTH workflow_packages.json & static_catalog_index.json restore!
            mutated = json.loads(orig_wf_bytes)
            mutated["plugins"] = [{"path": "bad/1.0.0", "sha256": "0" * 64}]
            wf_file.write_text(json.dumps(mutated, indent=2) + "\n", encoding="utf-8")
            with patch.object(catalog_invariants, "release_catalog_report", return_value={"ok": True, "problems": [], "_registry": object()}), \
                 patch.object(static_catalog_index, "build_index", side_effect=OSError("disk full during build")):
                res_exc_build = plugin_cli._finalize_recoverable_publish(
                    harness_root=root, config_dir=cfg_dir, install_root=inst_root,
                    catalog_path=wf_file, prior_catalog_bytes=orig_wf_bytes, prior_index_bytes=orig_idx_bytes,
                )
            self.assertFalse(res_exc_build["ok"])
            self.assertTrue(res_exc_build["rolled_back"])
            self.assertEqual(wf_file.read_bytes(), orig_wf_bytes)
            self.assertEqual(idx_file.read_bytes(), orig_idx_bytes)

            # 3b) Real write_index succeeds writing NEW static_catalog_index.json, then writing pin into
            #     workflow_packages.json raises OSError -> BOTH files restore (old pin matches old index)!
            wf_file.write_text(json.dumps(mutated, indent=2) + "\n", encoding="utf-8")
            orig_atomic = static_catalog_index._atomic_write_bytes
            write_calls = {"n": 0}
            def _fail_on_pin_write(target, payload, *, mode=None):
                write_calls["n"] += 1
                if Path(target) == wf_file and write_calls["n"] == 2:
                    raise OSError("disk full writing pin")
                return orig_atomic(target, payload, mode=mode)
            with patch.object(catalog_invariants, "release_catalog_report", return_value={"ok": True, "problems": [], "_registry": object()}), \
                 patch.object(static_catalog_index, "build_index", return_value={"schema": static_catalog_index.SCHEMA_VERSION, "invalidation_key": "k_new_mid", "plugins": ["A"]}), \
                 patch.object(static_catalog_index, "_atomic_write_bytes", side_effect=_fail_on_pin_write):
                res_exc_pin = plugin_cli._finalize_recoverable_publish(
                    harness_root=root, config_dir=cfg_dir, install_root=inst_root,
                    catalog_path=wf_file, prior_catalog_bytes=orig_wf_bytes, prior_index_bytes=orig_idx_bytes,
                )
            self.assertFalse(res_exc_pin["ok"])
            self.assertTrue(res_exc_pin["rolled_back"])
            self.assertEqual(wf_file.read_bytes(), orig_wf_bytes)
            self.assertEqual(idx_file.read_bytes(), orig_idx_bytes)

            # 3c) Real write_index writes BOTH new index & new pin, then readback fails -> BOTH files restore!
            wf_file.write_text(json.dumps(mutated, indent=2) + "\n", encoding="utf-8")
            with patch.object(
                catalog_invariants,
                "release_catalog_report",
                side_effect=[
                    {"ok": True, "problems": [], "_registry": object()},
                    {"ok": False, "problems": ["static_catalog_index.json: readback mismatch"]},
                ],
            ), patch.object(
                static_catalog_index,
                "build_index",
                return_value={"schema": static_catalog_index.SCHEMA_VERSION, "invalidation_key": "k_bad_rb", "plugins": ["A"]},
            ):
                res_fail = plugin_cli._finalize_recoverable_publish(
                    harness_root=root, config_dir=cfg_dir, install_root=inst_root,
                    catalog_path=wf_file, prior_catalog_bytes=orig_wf_bytes, prior_index_bytes=orig_idx_bytes,
                )
            self.assertFalse(res_fail["ok"])
            self.assertTrue(res_fail["rolled_back"])
            self.assertEqual(res_fail["publish_semantics"], "recoverable_one_command")
            self.assertEqual(wf_file.read_bytes(), orig_wf_bytes)
            self.assertEqual(idx_file.read_bytes(), orig_idx_bytes)

            # 3d) Single-lock _install_and_publish rollback: restores BOTH catalog & index (and unlinks index if
            #     absent before), retains copied package dir inert on disk, reports retained_unregistered_package_path!
            from gx_core.plugins.catalog import digest_files, read_package
            sample_pkg_dir = next(
                p.parent for p in sorted((HARNESS_ROOT / "plugins" / "installed").rglob("gx_plugin.json"))
                if json.loads(p.read_text(encoding="utf-8")).get("kind") == "knowledge"
            )
            pkg_files = read_package(sample_pkg_dir)
            pkg_sha = digest_files(pkg_files)
            with patch.object(
                catalog_invariants,
                "release_catalog_report",
                return_value={"ok": False, "problems": ["simulated invariant failure"], "_registry": None},
            ):
                inst_res, inst_failed = plugin_cli._install_and_publish(
                    pkg_files, pkg_sha,
                    harness_root=root, config_dir=cfg_dir, install_root=inst_root,
                    catalog_path=wf_file, write_index=True,
                )
            self.assertTrue(inst_failed)
            self.assertTrue(inst_res["catalog_publish"]["rolled_back"])
            self.assertEqual(wf_file.read_bytes(), orig_wf_bytes)
            self.assertEqual(idx_file.read_bytes(), orig_idx_bytes)
            retained = Path(inst_res["catalog_publish"]["retained_unregistered_package_path"])
            self.assertTrue(retained.is_dir(), "Newly copied physical package dir must remain inert on disk")

            # 3e) Successful recoverable one-command publish writes & reads back static_catalog_index.json!
            with patch.object(
                catalog_invariants,
                "release_catalog_report",
                side_effect=[
                    {"ok": True, "problems": [], "_registry": object()},
                    {"ok": True, "problems": []},
                ],
            ), patch.object(
                static_catalog_index,
                "build_index",
                return_value={"schema": static_catalog_index.SCHEMA_VERSION, "invalidation_key": "k2", "plugins": []},
            ):
                res_ok = plugin_cli._finalize_recoverable_publish(
                    harness_root=root, config_dir=cfg_dir, install_root=inst_root,
                    catalog_path=wf_file, prior_catalog_bytes=orig_wf_bytes, prior_index_bytes=orig_idx_bytes,
                )
            self.assertTrue(res_ok["ok"])
            self.assertFalse(res_ok["rolled_back"])
            self.assertEqual(res_ok["publish_semantics"], "recoverable_one_command")
            self.assertEqual(res_ok["static_catalog_invalidation_key"], "k2")
            self.assertTrue(idx_file.is_file())
            new_pin = json.loads(wf_file.read_bytes())[static_catalog_index.RELEASE_PIN_KEY]
            self.assertEqual(new_pin["sha256"], hashlib.sha256(idx_file.read_bytes()).hexdigest())

    # ------------------------------------------------------------------ Frozen core contracts & runtime tables
    def test_06_core_contracts_unchanged_from_9baf8ce1(self):
        """Zero new SQLite tables (both schema & runtime) and zero changes to the 4 canonical core contracts vs 9baf8ce1."""
        frozen_files = (
            "gx-h/contracts/mcp_tools.json",
            "gx-h/contracts/v6_revision.schema.json",
            "gx-h/contracts/db_schema.sql",
            "gx-h/gx_core/p0/harness_policy.py",
        )
        diff = subprocess.check_output(
            ["git", "diff", BASELINE_COMMIT, "--", *frozen_files],
            cwd=str(REPO_ROOT),
            text=True,
        )
        self.assertEqual(diff.strip(), "", f"Core contracts must remain untouched in Batch 1:\n{diff}")

        tbl_probe = r"""
        import json, tempfile
        from pathlib import Path
        from acceptance.harness_refactor.modules.research_study import ResearchStudy
        from gx_core.capabilities import shipped
        with tempfile.TemporaryDirectory() as td:
            grid = Path(td) / "grid.json"
            grid.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True,
                "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "c1", "x": 1}],
            }), encoding="utf-8")
            with ResearchStudy(
                Path(td) / "tbl",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                tables = sorted(
                    r[0] for r in s.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                )
                print(json.dumps({"tables": tables}))
        """
        base_tbls = _run_probe(self._baseline_product, tbl_probe)["tables"]
        cand_tbls = _run_probe(REPO_ROOT, tbl_probe)["tables"]
        self.assertEqual(cand_tbls, base_tbls, f"Batch 1 must add ZERO runtime SQLite tables! diff={set(cand_tbls) ^ set(base_tbls)}")


if __name__ == "__main__":
    unittest.main()
