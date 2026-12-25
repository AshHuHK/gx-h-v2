"""Phase 22 Commit 2 (P22-1) tests: audited org.gx.polymer-record-qc/1.1.0 (@3), deterministic closure,
comparable-observation reuse gate, and single-predicate cross-seat reusable visibility.

Covers:
  1. `sys.addaudithook` audit of `org.gx.polymer-record-qc/1.1.0/job-scripts/records.py` on real wwPDB
     mmCIF files (`1VYM.cif`, `9VGW.cif`): distinguishes declared input + content-digested
     `biopython`/`numpy` + stdlib/interpreter vs non-existent cache/import probes vs declared output dir
     writes (never widening allowlist to all of `site-packages`); cross-process byte-identical SHA-256;
     immutability of `1.0.0` (`@1`) and `@2` clear for stage2c_2b.
  2. Real cross-seat Lead <-> Module reuse (`REUSED`) on `deposited-polymer-record-qc@3` with public CIF;
     verifies `python_pkg:biopython`, `python_pkg:numpy`, `package_content_sha256:biopython`,
     `package_content_sha256:numpy`, `package_content_digest_spec == gx.pkg_digest/1`, and dual
     `at_launch` + `at_finish` completion observations; verifies `gx_task_context` surfaces
     `reusable_public_job_outputs` without modifying `v62_modules.verified_jobs` or expanding
     `visible_refs`; verifies `independent_repeat=True` always runs fresh.
  3. `required_data_sha256` key-presence assertion (`'required_data_sha256' in identity`), mutation
     invalidation, and `None` refusal (`independent_node`).
  4. Comparable-observation reuse gate across `pkg_digest.runtime_dependencies_verified_for_reuse`,
     `fence_admission` occupancy (unverified job neither adopted nor blocking fresh run!), `_run_node`
     reuse selector, `_active` `RUNNING` subscription settlement, and `v6_recipes._calibration_match`.
  5. Negative controls:
     - Cross-branch Lead derived transform explicitly granted to Module MUST NOT appear in
       `reusable_public_job_outputs` and MUST NOT cross-branch reuse (while within-same-`private_branch`
       reuse remains intact!);
     - Isolated module (`communication='isolated'`) excluded;
     - Active recipe holdout excluded from `reusable_public_job_outputs`;
     - `RUNNING` job excluded from `reusable_public_job_outputs`;
     - `disable_cross_node_reuse=True` forces `independent_node`.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from unittest import mock

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch, draft as make_draft
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest, pkg_digest, registry, shipped
from gx_core.domain import ids
from gx_core.p0 import manifest as execution_manifest, recipe_holdout, v6_jobs, v6_native, v6_recipes
from gx_core.persistence import store
from gx_core.plugins import catalog as plugin_catalog


REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_V1_DIR = HARNESS_ROOT / "plugins/installed/org.gx.polymer-record-qc/1.0.0"
PLUGIN_V1_1_DIR = HARNESS_ROOT / "plugins/installed/org.gx.polymer-record-qc/1.1.0"
RECORDS_V1_1_SCRIPT = PLUGIN_V1_1_DIR / "job-scripts/records.py"
CIF_1VYM = REPO_ROOT / "examples/pcna/data/1VYM.cif"
CIF_9VGW = REPO_ROOT / "examples/pcna/data/9VGW.cif"
CIF_6EQE = REPO_ROOT / "examples/ispetase-immobilization/materials/6EQE.cif"


_AUDIT_WRAPPER = r"""
import os, runpy, sys, json

log_path = sys.argv[1]
target_script = sys.argv[2]
target_argv = [target_script, *sys.argv[3:]]
events = []

def _hook(event, args):
    if event == "open":
        path_arg = args[0]
        mode = args[1] if len(args) > 1 else ""
        if isinstance(path_arg, (str, bytes, os.PathLike)):
            p = os.fsdecode(path_arg)
            events.append({
                "path": p,
                "abspath": os.path.abspath(p),
                "realpath": os.path.realpath(p),
                "mode": str(mode or ""),
                "existed": os.path.exists(p),
            })

sys.addaudithook(_hook)
sys.argv = target_argv
try:
    runpy.run_path(target_script, run_name="__main__")
finally:
    with open(log_path, "w", encoding="utf-8") as fh:
        json.dump(events, fh)
"""


def _allowed_stdlib_and_interpreter_roots() -> list[str]:
    roots = set()
    for key in ("stdlib", "platstdlib", "include", "platinclude", "data"):
        p = sysconfig.get_path(key)
        if p:
            roots.add(os.path.realpath(p))
            roots.add(os.path.abspath(p))
    for base in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix):
        if base:
            roots.add(os.path.realpath(base))
            roots.add(os.path.abspath(base))
    # Do NOT allow purelib/platlib (site-packages) wholesale — remove them!
    site_roots = set()
    for key in ("purelib", "platlib"):
        p = sysconfig.get_path(key)
        if p:
            site_roots.add(os.path.realpath(p))
            site_roots.add(os.path.abspath(p))
    return sorted(roots), sorted(site_roots)


def _is_under(path: str, roots: list[str]) -> bool:
    for r in roots:
        if path == r or path.startswith(r.rstrip(os.sep) + os.sep):
            return True
    return False


class Phase22P1QcReuseTests(unittest.TestCase):
    def test_01_sys_addaudithook_closure_cross_process_determinism_and_version_isolation(self):
        """Audit records.py file opens on 1VYM.cif & 9VGW.cif without allowing arbitrary site-packages."""
        # 1) Immutability of 1.0.0 (@1) and @2 clear
        self.assertEqual(
            plugin_catalog.package_digest(PLUGIN_V1_DIR),
            "9c2c30524aa079981718ff3e902b12501305870cf61197ea4d0e2218ecc6d61b",
        )
        wf_pkg = json.loads((HARNESS_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        all_paths = [p["path"] for p in wf_pkg.get("plugins", ())]
        self.assertIn("org.gx.polymer-record-qc/1.0.0", all_paths)
        self.assertIn("org.gx.polymer-record-qc/1.1.0", all_paths)
        self.assertNotIn("org.gx.polymer-record-qc/2.0.0", all_paths)

        # Manifest domain & contract checks clean
        m_doc = json.loads((PLUGIN_V1_1_DIR / "methods/polymer-records.json").read_text(encoding="utf-8"))["manifest"]
        self.assertEqual(cap_manifest.domain_problems(m_doc), [])
        self.assertEqual(cap_contract.method_contract_problems(m_doc), [])

        # Collect exact content-digested package files for biopython + numpy (NEVER all site-packages!)
        digested_files: set[str] = set()
        digested_dirs: set[str] = set()
        for pkg in ("biopython", "numpy"):
            pairs = pkg_digest.collect_distribution_files(pkg)
            self.assertTrue(pairs, f"Expected installed files for {pkg}")
            for _, abs_p in pairs:
                digested_files.add(os.path.realpath(abs_p))
                digested_files.add(os.path.abspath(abs_p))
                digested_dirs.add(os.path.dirname(os.path.realpath(abs_p)))
        base_roots, site_roots = _allowed_stdlib_and_interpreter_roots()

        for cif_path in (CIF_1VYM, CIF_9VGW):
            self.assertTrue(cif_path.is_file(), f"Missing repo mmCIF fixture: {cif_path}")
            with self.subTest(cif=cif_path.name), tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out1 = td_path / "run1"
                out2 = td_path / "run2"
                audit_log = td_path / "audit.json"
                wrapper = td_path / "audit_wrap.py"
                wrapper.write_text(_AUDIT_WRAPPER, encoding="utf-8")

                # Run 1 under sys.addaudithook (-I -B matching manifest argv)
                proc1 = subprocess.run(
                    [sys.executable, "-I", "-B", str(wrapper), str(audit_log), str(RECORDS_V1_1_SCRIPT),
                     "--structure", str(cif_path), "--out", str(out1)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc1.returncode, 0, proc1.stderr)

                # Run 2 in completely independent fresh subprocess -> byte-identical SHA-256!
                proc2 = subprocess.run(
                    [sys.executable, "-I", "-B", str(RECORDS_V1_1_SCRIPT),
                     "--structure", str(cif_path), "--out", str(out2)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc2.returncode, 0, proc2.stderr)

                b1 = (out1 / "polymer-records.json").read_bytes()
                b2 = (out2 / "polymer-records.json").read_bytes()
                self.assertEqual(hashlib.sha256(b1).hexdigest(), hashlib.sha256(b2).hexdigest())

                # Audit every single open() call!
                events = json.loads(audit_log.read_text(encoding="utf-8"))
                self.assertTrue(events, "Audit hook must capture open() events")
                cif_real = os.path.realpath(str(cif_path))
                script_real = os.path.realpath(str(RECORDS_V1_1_SCRIPT))
                out1_real = os.path.realpath(str(out1))
                log_real = os.path.realpath(str(audit_log))
                unexpected_site_reads = []
                unexpected_writes = []
                seen_digested_reads = 0
                for ev in events:
                    rp = ev["realpath"]
                    ap = ev["abspath"]
                    mode = ev["mode"]
                    is_write = any(ch in mode for ch in ("w", "a", "x", "+"))
                    if is_write:
                        if rp == log_real or _is_under(rp, [out1_real]):
                            continue
                        unexpected_writes.append(ev)
                        continue
                    # Ignore non-existent cache/import probes (e.g. __pycache__/.pyc/missing .so)
                    if not ev["existed"] or "__pycache__" in rp or rp.endswith((".pyc", ".pyo")):
                        continue
                    if rp in (cif_real, script_real):
                        continue
                    if rp in digested_files or ap in digested_files:
                        seen_digested_reads += 1
                        continue
                    # Explicitly check site-packages: MUST NOT read any non-digested package inside site-packages!
                    if _is_under(rp, site_roots) or _is_under(ap, site_roots):
                        # Only allow .pth / dist-info metadata belonging to biopython/numpy or interpreter site startup
                        base_name = os.path.basename(rp)
                        if base_name.endswith(".pth") or "sitecustomize" in base_name or "distutils-precedence" in base_name:
                            continue
                        unexpected_site_reads.append(ev)
                        continue
                    # System libs (/usr, /lib, /etc, /proc, /dev) or Python stdlib/interpreter
                    if _is_under(rp, base_roots) or rp.startswith(("/usr/", "/lib/", "/lib64/", "/etc/", "/proc/", "/dev/")):
                        continue
                    unexpected_site_reads.append(ev)

                self.assertGreater(seen_digested_reads, 10, "Expected reads inside content-digested biopython/numpy")
                self.assertEqual(unexpected_writes, [], f"Unexpected writes outside --out: {unexpected_writes}")
                self.assertEqual(unexpected_site_reads, [], f"Unexpected non-digested reads: {unexpected_site_reads}")

    def test_02_cross_seat_lead_module_reuse_dep_pins_visibility_and_independent_repeat(self):
        """Real Lead -> Module cross-seat REUSED on deposited-polymer-record-qc@3 + verified dep closure."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cif = root / "1VYM.cif"
            cif.write_bytes(CIF_1VYM.read_bytes())
            with ResearchStudy(
                root / "study",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["deposited-polymer-record-qc@3"],
                    "input_files": [{"path": str(cif), "role": "structure"}],
                },
            ) as s:
                cif_ref = s.materials[0]
                # 1) Lead submits deposited-polymer-record-qc@3 on public CIF
                br_op = {**make_branch("b_lead"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}}
                dec_lead = make_draft(
                    br_op,
                    {
                        "op": "add_node",
                        "branch": "local:b_lead",
                        "node": "local:n_lead_qc",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Inventory deposited polymer records on 1VYM.",
                    },
                    evidence=(),
                )
                r_lead = s.call(s.lead, v6_native.DECIDE, {"decision": dec_lead}, "lead-qc")
                lead_nid = r_lead["aliases"]["local:n_lead_qc"]
                lead_node = s.settle(lead_nid)
                self.assertEqual(lead_node["status"], "SUCCEEDED")
                lead_job_id = lead_node["job_id"]

                # Verify Biopython + NumPy pins in identity, admission, and dual launch/finish completion observations!
                att = s.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (lead_nid,)).fetchone()
                ident = json.loads(att["identity_json"])
                self.assertEqual(ident["version"], 2)
                self.assertEqual(ident["randomness"], [{"mode": "deterministic"}])
                self.assertIn("public_inputs", ident)
                mdeps = ident["method_dependencies"]
                for k in ("python_pkg:biopython", "python_pkg:numpy", "package_content_sha256:biopython", "package_content_sha256:numpy"):
                    self.assertIn(k, mdeps, f"Missing {k} in identity.method_dependencies")
                proof = execution_manifest.read_manifest(s.conn, lead_job_id)
                self.assertEqual(
                    proof["admission"]["method_dependencies"].get("package_content_digest_spec"),
                    pkg_digest.DIGEST_SPEC,
                )
                self.assertTrue(pkg_digest.runtime_dependencies_verified_for_reuse(proof["admission"], proof["completion"]))
                self.assertTrue(v6_jobs._completed_job_reusable(s.conn, lead_job_id))

                # 2) Bind next Lead turn after settlement and open non-isolated Module with the SAME public CIF
                s.next_actor("run")
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect 1VYM polymer records",
                        "expected_delivery": "Polymer QC summary",
                        "input_refs": [cif_ref],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "sub_budget": {"api_calls": 8, "worker_tasks": 4, "job_submissions": 4, "cpu_seconds": 180},
                        "operation_key": "open-mod-qc",
                    },
                    "open-mod-qc",
                )
                mid = opened["module_instance_id"]
                mod_actor = s.next_actor(f"module:{mid}")
                # Opening brief must NOT insert Lead's job into v62_modules.verified_jobs or expand visible_refs!
                mod_brief = s.brief(mod_actor)
                self.assertEqual(mod_brief.get("verified_jobs") or [], [])
                self.assertNotIn(lead_node["result_ref"], mod_brief.get("evidence_refs") or [])

                # Natural gx_task_context refresh surfaces reusable_public_job_outputs via single predicate
                ctx_resp = s.call(mod_actor, "gx_task_context", {"full": True}, "mod-ctx-1")
                reusables = (ctx_resp.get("authorized_read_locators") or {}).get("reusable_public_job_outputs") or []
                self.assertEqual(len(reusables), 1)
                self.assertEqual(reusables[0]["node_id"], lead_nid)
                self.assertEqual(reusables[0]["capability"], "deposited-polymer-record-qc@3")
                # Unauthorized output ref is NOT leaked into module's advisory entry
                self.assertNotIn("result_ref", reusables[0])

                # 3) Module dispatches deposited-polymer-record-qc@3 on the same public CIF -> REUSED!
                mod_branch = mod_brief["module"]["branch_id"]
                dec_mod = make_draft(
                    {
                        "op": "add_node",
                        "branch": mod_branch,
                        "node": "local:n_mod_reuse",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Reuse deterministic polymer QC on 1VYM.",
                    },
                    {
                        "op": "add_node",
                        "branch": mod_branch,
                        "node": "local:n_mod_fresh",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Independent repeat of polymer QC on 1VYM.",
                        "independent_repeat": True,
                    },
                    evidence=(),
                )
                r_mod = s.call(mod_actor, v6_native.DECIDE, {"decision": dec_mod}, "mod-qc-both")
                nid_reuse = r_mod["aliases"]["local:n_mod_reuse"]
                nid_fresh = r_mod["aliases"]["local:n_mod_fresh"]

                row_reuse = s.settle(nid_reuse)
                row_fresh = s.settle(nid_fresh)
                self.assertEqual(row_reuse["status"], "REUSED")
                self.assertEqual(row_reuse["job_id"], lead_job_id)
                att_reuse = s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (nid_reuse,)).fetchone()
                self.assertEqual(att_reuse["reused_from"], lead_nid)

                # independent_repeat=True MUST run fresh!
                self.assertEqual(row_fresh["status"], "SUCCEEDED")
                self.assertNotEqual(row_fresh["job_id"], lead_job_id)
                att_fresh = s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (nid_fresh,)).fetchone()
                self.assertIsNone(att_fresh["reused_from"])

    def test_03_required_data_sha256_key_presence_mutation_and_none_refusal(self):
        """Assert 'required_data_sha256' in identity, mutation changes exec_key, and None forces independent_node."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_in = root / "in.json"
            f_in.write_text(json.dumps({"synthetic": True, "method_id": "fixture-grid", "method_version": "1",
                                        "candidates": [{"candidate_id": "a", "x": 1.0}]}))
            req_data = root / "ref_table.txt"
            req_data.write_text("v1-data\n", encoding="utf-8")
            with ResearchStudy(
                root / "reqdata",
                spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f_in), "role": "grid"}]},
            ) as s:
                method = registry.candidate(s.conn, shipped.GRID)
                m_copy = {
                    **method,
                    "manifest": {**method["manifest"], "required_data": [str(req_data)]},
                }
                entries = [{"role": "grid", "sha256": hashlib.sha256(f_in.read_bytes()).hexdigest()}]
                id1 = v6_jobs.method_identity(s.conn, s.run_id, shipped.GRID, m_copy, entries, {"operation": "op1"})
                self.assertIn("required_data_sha256", id1)
                self.assertIsNotNone(id1["required_data_sha256"])

                # Mutating required_data changes required_data_sha256 & exec_key
                req_data.write_text("v2-mutated-data\n", encoding="utf-8")
                id2 = v6_jobs.method_identity(s.conn, s.run_id, shipped.GRID, m_copy, entries, {"operation": "op1"})
                self.assertIn("required_data_sha256", id2)
                self.assertNotEqual(id1["required_data_sha256"], id2["required_data_sha256"])
                self.assertNotEqual(ids.sha256_of_obj(id1), ids.sha256_of_obj(id2))

                # When required_data_sha256 is None (unpinnable), _reuse_scope MUST refuse reuse (independent_node)!
                id_none = {**id1, "required_data_sha256": None}
                dummy_node = {"node_id": "node_unpinnable", "run_id": s.run_id, "branch_id": "br_1", "spec_json": "{}"}
                rscope = v6_jobs._reuse_scope(s.conn, dummy_node, [s.materials[0]], id_none, method_manifest=m_copy["manifest"])
                self.assertEqual(rscope, {"independent_node": "node_unpinnable"})

    def test_04_comparable_observation_reuse_gate_occupancy_subscription_and_calibration(self):
        """Missing/incomparable runtime dep observations decline reuse, do NOT occupy exec_key, block subscriber adoption, and reject calibration."""
        adm = {
            "method_dependencies": {
                "python_pkg:biopython": "1.88",
                "python_pkg:numpy": "1.26.4",
                "package_content_digest_spec": pkg_digest.DIGEST_SPEC,
                "package_content_sha256:biopython": "a" * 64,
                "package_content_sha256:numpy": "b" * 64,
            }
        }
        good_snap = {
            "digest_spec": pkg_digest.DIGEST_SPEC,
            "dists": {"biopython": "1.88", "numpy": "1.26.4"},
            "package_content_sha256": {"biopython": "a" * 64, "numpy": "b" * 64},
        }
        # 1) Pure unit checks on pkg_digest.runtime_dependencies_verified_for_reuse
        self.assertTrue(pkg_digest.runtime_dependencies_verified_for_reuse(adm, {"runtime_dependencies": {"at_launch": good_snap, "at_finish": good_snap}}))
        # No declared deps -> True even without runtime_dependencies
        self.assertTrue(pkg_digest.runtime_dependencies_verified_for_reuse({"method_dependencies": {}}, {"status": "SUCCEEDED"}))
        # Missing completion / runtime_dependencies -> False (even though conflict is None!)
        self.assertIsNone(pkg_digest.runtime_dependency_conflict(adm, {"status": "SUCCEEDED"}))
        self.assertFalse(pkg_digest.runtime_dependencies_verified_for_reuse(adm, {"status": "SUCCEEDED"}))
        # Missing at_finish -> False
        self.assertFalse(pkg_digest.runtime_dependencies_verified_for_reuse(adm, {"runtime_dependencies": {"at_launch": good_snap}}))
        # Mismatched digest_spec -> conflict is None, reuse verified is False!
        wrong_spec = {**good_snap, "digest_spec": "gx.pkg_digest/99"}
        self.assertIsNone(pkg_digest.runtime_dependency_conflict(adm, {"runtime_dependencies": {"at_launch": wrong_spec, "at_finish": wrong_spec}}))
        self.assertFalse(pkg_digest.runtime_dependencies_verified_for_reuse(adm, {"runtime_dependencies": {"at_launch": wrong_spec, "at_finish": wrong_spec}}))
        # Missing numpy digest in finish snap -> False
        partial_snap = {**good_snap, "package_content_sha256": {"biopython": "a" * 64}}
        self.assertFalse(pkg_digest.runtime_dependencies_verified_for_reuse(adm, {"runtime_dependencies": {"at_launch": good_snap, "at_finish": partial_snap}}))
        # Version-only python_pkg:* requirement without content_digest_packages
        adm_ver_only = {"method_dependencies": {"python_pkg:jsonschema": "4.23.0"}}
        ver_snap = {"dists": {"jsonschema": "4.23.0"}}
        self.assertTrue(pkg_digest.runtime_dependencies_verified_for_reuse(adm_ver_only, {"runtime_dependencies": {"at_launch": ver_snap, "at_finish": ver_snap}}))
        self.assertFalse(pkg_digest.runtime_dependencies_verified_for_reuse(adm_ver_only, {"runtime_dependencies": {"at_launch": {"dists": {}}, "at_finish": {"dists": {}}}}))

        # 2) Real DB integration: unverified completed job -> (a) declined by reuse, (b) does NOT occupy exec_key,
        #    (c) RUNNING subscriber settles BLOCKED (not REUSED), (d) v6_recipes._calibration_match returns False!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cif = root / "1VYM.cif"
            cif.write_bytes(CIF_1VYM.read_bytes())
            with ResearchStudy(
                root / "unverif",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["deposited-polymer-record-qc@3"],
                    "input_files": [{"path": str(cif), "role": "structure"}],
                },
            ) as s:
                cif_ref = s.materials[0]
                br_op = {**make_branch("b1"), "budget_limits": {"job_submissions": 4, "cpu_seconds": 180}}
                dec1 = make_draft(
                    br_op,
                    {
                        "op": "add_node",
                        "branch": "local:b1",
                        "node": "local:n1",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Run 1",
                    },
                    evidence=(),
                )
                r1 = s.call(s.lead, v6_native.DECIDE, {"decision": dec1}, "d1")
                n1 = r1["aliases"]["local:n1"]
                row1 = s.settle(n1)
                job1 = row1["job_id"]

                # Strip runtime_dependencies from Job 1's completion manifest (simulating legacy/unobserved worker)
                mrow = s.conn.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?", (job1,)).fetchone()
                comp = json.loads(mrow["completion_json"])
                orig_rt_deps = comp.pop("runtime_dependencies", None)
                comp_json = ids.canonical_json(comp)
                comp_sha = ids.sha256_of_obj(comp)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
                        (comp_json, comp_sha, job1),
                    )
                self.assertFalse(execution_manifest.has_runtime_dependency_conflict(s.conn, job1))
                self.assertFalse(execution_manifest.runtime_dependencies_verified_for_reuse(s.conn, job1))
                self.assertFalse(v6_jobs._completed_job_reusable(s.conn, job1))

                # (a) & (b): Dispatch an identical second node -> MUST decline reuse AND NOT raise occupancy conflict -> runs fresh SUCCEEDED!
                s.next_actor("run")
                dec2 = make_draft(
                    {
                        "op": "add_node",
                        "branch": row1["branch_id"],
                        "node": "local:n2",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Run 2 after unverified Run 1",
                    },
                    evidence=(),
                )
                r2 = s.call(s.lead, v6_native.DECIDE, {"decision": dec2}, "d2")
                n2 = r2["aliases"]["local:n2"]
                row2 = s.settle(n2)
                self.assertEqual(row2["status"], "SUCCEEDED")
                self.assertNotEqual(row2["job_id"], job1)
                att2 = s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (n2,)).fetchone()
                self.assertIsNone(att2["reused_from"])

                # (c1): Physical Job already SUCCEEDED (unverified) while logical sender node is still RUNNING ->
                # unified _job_occupies_exec_key MUST return False and _subscribe MUST refuse subscription!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_nodes SET status='RUNNING' WHERE node_id=?", (n1,))
                self.assertFalse(v6_jobs._job_occupies_exec_key(s.conn, v6_jobs._node(s.conn, s.run_id, n1)))
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_nodes SET status='SUCCEEDED' WHERE node_id=?", (n1,))

                # (c2-a) Codex + Architect R02 regression — qualified replacement n2 ALREADY SUCCEEDED:
                # When a second subscriber detaches from unverified job1 while a qualified replacement n2
                # ALREADY SUCCEEDED with the same exec_key, it MUST converge immediately as REUSED from n2
                # (ZERO waiting deadlock, ZERO duplicate physical run, NEVER re-subscribing to job1!).
                jobs_before_c2a = s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                s.next_actor("run")
                dec_c2a = make_draft(
                    {
                        "op": "add_node",
                        "branch": row1["branch_id"],
                        "node": "local:n_sub_adopt_succ",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Detached subscriber adopting already-succeeded replacement n2",
                    },
                    evidence=(),
                )
                r_c2a = s.call(s.lead, v6_native.DECIDE, {"decision": dec_c2a}, "d_c2a")
                n_sub_succ = r_c2a["aliases"]["local:n_sub_adopt_succ"]
                v6_jobs._compile(s.conn, v6_jobs._node(s.conn, s.run_id, n_sub_succ), [cif_ref])
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_nodes SET status='RUNNING', job_id=? WHERE node_id=?", (job1, n_sub_succ))
                    s.conn.execute("UPDATE v6_job_attempts SET reused_from=? WHERE node_id=?", (n1, n_sub_succ))
                adv_c2a = v6_jobs.advance(s.conn, s.run_id)
                self.assertEqual(adv_c2a.get("reused"), 1)
                self.assertEqual(adv_c2a.get("waiting", 0), 0)
                c2a_row = v6_jobs._node(s.conn, s.run_id, n_sub_succ)
                self.assertEqual(c2a_row["status"], "REUSED")
                self.assertEqual(c2a_row["job_id"], row2["job_id"])
                self.assertEqual(
                    s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (n_sub_succ,)).fetchone()["reused_from"],
                    n2,
                )
                self.assertEqual(
                    s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    jobs_before_c2a,
                )

                # (c2-b) Codex + Architect R02 regression — qualified replacement currently RUNNING:
                # When replacement n2 is RUNNING (in-flight) while a detached subscriber retries, it MUST
                # subscribe cleanly to n2 (NEVER back to declined job1!), and settle REUSED once n2 finishes!
                s.next_actor("run")
                dec_c2b = make_draft(
                    {
                        "op": "add_node",
                        "branch": row1["branch_id"],
                        "node": "local:n_sub_adopt_run",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Detached subscriber subscribing to in-flight replacement n2",
                    },
                    evidence=(),
                )
                r_c2b = s.call(s.lead, v6_native.DECIDE, {"decision": dec_c2b}, "d_c2b")
                n_sub_run = r_c2b["aliases"]["local:n_sub_adopt_run"]
                v6_jobs._compile(s.conn, v6_jobs._node(s.conn, s.run_id, n_sub_run), [cif_ref])
                with store.transaction(s.conn):
                    # Temporarily model n2's verified job as in-flight RUNNING (and hide n_sub_succ from candidates)
                    s.conn.execute("UPDATE v6_nodes SET status='CANCELLED' WHERE node_id=?", (n_sub_succ,))
                    s.conn.execute("UPDATE v6_nodes SET status='RUNNING', result_ref=NULL WHERE node_id=?", (n2,))
                    s.conn.execute("UPDATE jobs SET status='RUNNING' WHERE job_id=?", (row2["job_id"],))
                    s.conn.execute("UPDATE v6_nodes SET status='RUNNING', job_id=? WHERE node_id=?", (job1, n_sub_run))
                    s.conn.execute("UPDATE v6_job_attempts SET reused_from=? WHERE node_id=?", (n1, n_sub_run))
                svc_c2b = v6_jobs.JobService(s.conn)
                out_c2b = v6_jobs._active(s.conn, v6_jobs._node(s.conn, s.run_id, n_sub_run), svc_c2b)
                self.assertEqual(out_c2b, "subscribed")
                mid_c2b = v6_jobs._node(s.conn, s.run_id, n_sub_run)
                self.assertEqual(mid_c2b["status"], "RUNNING")
                self.assertEqual(mid_c2b["job_id"], row2["job_id"])
                self.assertEqual(
                    s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (n_sub_run,)).fetchone()["reused_from"],
                    n2,
                )
                # Once replacement n2 completes SUCCEEDED -> detached subscriber converges as REUSED (zero extra job!)
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id=?", (row2["job_id"],))
                    s.conn.execute("UPDATE v6_nodes SET status='SUCCEEDED', result_ref=? WHERE node_id=?", (row2["result_ref"], n2))
                out_c2b_end = v6_jobs._active(s.conn, v6_jobs._node(s.conn, s.run_id, n_sub_run), svc_c2b)
                self.assertEqual(out_c2b_end, "settled")
                end_c2b = v6_jobs._node(s.conn, s.run_id, n_sub_run)
                self.assertEqual(end_c2b["status"], "REUSED")
                self.assertEqual(end_c2b["job_id"], row2["job_id"])
                self.assertEqual(
                    s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    jobs_before_c2a,
                )

                # (c2-c): RUNNING subscriber whose physical Job finishes SUCCEEDED without comparable
                # runtime observations when NO qualified replacement exists MUST NOT settle as BLOCKED (R03 §3.2):
                # it MUST detach, emit v6.node.reuse_declined preserving source provenance, and run ONE
                # fresh physical job cleanly within existing authorization & budget (never re-subscribing)!
                comp2_row = s.conn.execute(
                    "SELECT completion_json FROM p0_execution_manifests WHERE job_id=?", (row2["job_id"],)
                ).fetchone()
                comp2 = json.loads(comp2_row["completion_json"])
                comp2["runtime_dependencies"] = []
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_nodes SET status='CANCELLED' WHERE node_id=?", (n_sub_run,))
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
                        (ids.canonical_json(comp2), ids.sha256_of_obj(comp2), row2["job_id"]),
                    )
                s.next_actor("run")
                dec3 = make_draft(
                    {
                        "op": "add_node",
                        "branch": row1["branch_id"],
                        "node": "local:n_sub",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [cif_ref],
                        "parameters": {},
                        "question": "Subscriber to unverified running job",
                    },
                    evidence=(),
                )
                r3 = s.call(s.lead, v6_native.DECIDE, {"decision": dec3}, "d3")
                n_sub = r3["aliases"]["local:n_sub"]
                # Compile n_sub's attempt then attach it as a RUNNING subscriber to unverified job1
                att1 = s.conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (n1,)).fetchone()
                sub_node_pre = v6_jobs._node(s.conn, s.run_id, n_sub)
                v6_jobs._compile(s.conn, sub_node_pre, [cif_ref])
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE v6_nodes SET status='RUNNING', job_id=? WHERE node_id=?",
                        (job1, n_sub),
                    )
                    s.conn.execute(
                        "UPDATE v6_job_attempts SET reused_from=? WHERE node_id=?",
                        (n1, n_sub),
                    )
                svc = v6_jobs.JobService(s.conn)
                outcome = v6_jobs._active(s.conn, v6_jobs._node(s.conn, s.run_id, n_sub), svc)
                self.assertEqual(outcome, "dispatched")
                declined_ev = s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.node.reuse_declined' AND subject_id=?",
                    (s.run_id, n_sub),
                ).fetchone()
                self.assertIsNotNone(declined_ev)
                self.assertEqual(json.loads(declined_ev["payload_json"])["declined_job_id"], job1)
                self.assertEqual(json.loads(declined_ev["payload_json"])["physical_owner"], n1)
                sub_settled = s.settle(n_sub)
                self.assertEqual(sub_settled["status"], "SUCCEEDED")
                self.assertNotEqual(sub_settled["job_id"], job1)
                self.assertIsNotNone(sub_settled["result_ref"])
                sub_att = s.conn.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (n_sub,)).fetchone()
                self.assertIsNone(sub_att["reused_from"])

                # (c3): True runtime_dependency_conflict on subscribed physical job STILL settles as BLOCKED!
                comp_conflict = json.loads(comp_json)
                mut_rt = json.loads(json.dumps(orig_rt_deps or {}))
                mut_rt["mutated_during_execution"] = True
                comp_conflict["runtime_dependencies"] = mut_rt
                comp_conflict["runtime_dependency_conflict"] = {
                    "mutated_during_execution": True,
                    "mismatches": [{"package": "biopython", "expected": "admitted", "observed": "mutated"}],
                }
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
                        (ids.canonical_json(comp_conflict), ids.sha256_of_obj(comp_conflict), job1),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,operation_key,status,spec_json,exec_key,job_id,result_ref) "
                        "VALUES('node_sub_conflict',?,?,?,?,?,'RUNNING',?,?,?,NULL)",
                        (s.run_id, row1["branch_id"], row1["version"], row1["decision_ref"], "op_sub_conflict",
                         row1["spec_json"], row1["exec_key"], job1),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256,reused_from) "
                        "VALUES('node_sub_conflict',?,'op_sub_conflict',?,?,?,?,?,?)",
                        (s.run_id, att1["plan_key"], att1["exec_key"], att1["identity_json"],
                         att1["request_json"], att1["request_sha256"], n1),
                    )
                fake_svc = mock.Mock()
                fake_svc.status.return_value = {"job_id": job1, "terminal": True, "status": "SUCCEEDED"}
                v6_jobs._active(s.conn, v6_jobs._node(s.conn, s.run_id, "node_sub_conflict"), fake_svc)
                conf_row = s.conn.execute("SELECT status, result_ref FROM v6_nodes WHERE node_id='node_sub_conflict'").fetchone()
                self.assertEqual(conf_row["status"], "BLOCKED")
                self.assertIsNone(conf_row["result_ref"])
                # Restore unverified manifest for (d) calibration test
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
                        (comp_json, comp_sha, job1),
                    )

                # (d): v6_recipes._calibration_match MUST return False on unverified Job 1!
                step = {
                    "capability": "deposited-polymer-record-qc@3",
                    "method_digest": shipped.portable_digest(registry.candidate(s.conn, "deposited-polymer-record-qc@3")["bundle"]),
                    "inputs": [{"input": "structure"}],
                    "parameters": {},
                }
                self.assertFalse(
                    v6_recipes._calibration_match(
                        s.conn, s.run_id, step, {"structure": cif_ref},
                        {"job_id": job1, "node_id": n1, "completion_sha256": comp_sha},
                    )
                )

    def test_05_negative_controls_derived_input_isolated_disable_reuse_running_and_holdout(self):
        """Derived input granted to Module stays private_branch (no cross-branch reuse; within-branch still reuses); isolated/holdout/RUNNING/disable_reuse excluded."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cif1 = root / "1VYM.cif"
            cif2 = root / "9VGW.cif"
            cif1.write_bytes(CIF_1VYM.read_bytes())
            cif2.write_bytes(CIF_9VGW.read_bytes())
            with ResearchStudy(
                root / "neg",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["deposited-polymer-record-qc@3"],
                    "input_files": [
                        {"path": str(cif1), "role": "structure"},
                        {"path": str(cif2), "role": "holdout_structure"},
                    ],
                },
            ) as s:
                pub_cif, hold_cif = s.materials[0], s.materials[1]

                # 1) Create a REAL Lead derived_transform artifact via gx_python_transform (NOT a Run public original!)
                #    and grant it explicitly to Module!
                tf_res = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [pub_cif],
                        "output_filename": "lead_derived_1vym.cif",
                        "description": "Create Lead-derived copy of 1VYM mmCIF for cross-branch reuse negative control.",
                        "code": (
                            "from pathlib import Path\n"
                            "src = Path(INPUTS[0]['path']).read_text(encoding='utf-8')\n"
                            "Path(OUTPUT_PATH).write_text(src + '\\n# lead derived copy\\n', encoding='utf-8')\n"
                        ),
                        "operation_key": "tf-derived-1vym",
                    },
                    "tf-derived-1vym",
                )
                derived_ref = tf_res["artifact_ref"]

                # Lead runs deposited-polymer-record-qc@3 on derived_ref TWICE in Lead's own branch:
                # first succeeds, second reuses WITHIN Lead's own private_branch!
                br_lead = {**make_branch("b_priv"), "budget_limits": {"job_submissions": 6, "cpu_seconds": 240}}
                d_priv = make_draft(
                    br_lead,
                    {
                        "op": "add_node",
                        "branch": "local:b_priv",
                        "node": "local:n_priv1",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [derived_ref],
                        "parameters": {},
                        "question": "Private derived input run 1",
                    },
                    evidence=(),
                )
                r_priv1 = s.call(s.lead, v6_native.DECIDE, {"decision": d_priv}, "lead-priv-1")
                nid_priv1 = r_priv1["aliases"]["local:n_priv1"]
                row_priv1 = s.settle(nid_priv1)
                self.assertEqual(row_priv1["status"], "SUCCEEDED")
                att_priv1 = json.loads(s.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (nid_priv1,)).fetchone()[0])
                self.assertIn("private_branch", att_priv1)
                self.assertNotIn("public_inputs", att_priv1)

                # Within-same-private_branch reuse STILL works!
                s.next_actor("run")
                d_priv2 = make_draft(
                    {
                        "op": "add_node",
                        "branch": row_priv1["branch_id"],
                        "node": "local:n_priv2",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [derived_ref],
                        "parameters": {},
                        "question": "Within same private branch reuse",
                    },
                    evidence=(),
                )
                r_priv2 = s.call(s.lead, v6_native.DECIDE, {"decision": d_priv2}, "lead-priv-2")
                row_priv2 = s.settle(r_priv2["aliases"]["local:n_priv2"])
                self.assertEqual(row_priv2["status"], "REUSED")
                self.assertEqual(row_priv2["job_id"], row_priv1["job_id"])

                # Now open Module explicitly granted BOTH pub_cif AND derived_ref!
                s.next_actor("run")
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect granted derived CIF",
                        "expected_delivery": "QC summary",
                        "input_refs": [pub_cif, derived_ref],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "sub_budget": {"api_calls": 8, "worker_tasks": 4, "job_submissions": 4, "cpu_seconds": 180},
                        "operation_key": "open-mod-derived",
                    },
                    "open-mod-derived",
                )
                mid = opened["module_instance_id"]
                mod_actor = s.next_actor(f"module:{mid}")
                # Lead's derived job MUST NOT appear in reusable_public_job_outputs for Module!
                reusables = v6_jobs.reusable_public_job_outputs(
                    s.conn, s.run_id, scope=f"module:{mid}", authorized_refs=[pub_cif, derived_ref],
                )
                self.assertEqual(reusables, [])
                # Module running deposited-polymer-record-qc@3 on derived_ref MUST run FRESH (no cross-branch reuse)!
                mod_branch = s.brief(mod_actor)["module"]["branch_id"]
                d_mod = make_draft(
                    {
                        "op": "add_node",
                        "branch": mod_branch,
                        "node": "local:n_mod_priv",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [derived_ref],
                        "parameters": {},
                        "question": "Module run on Lead-derived input",
                    },
                    evidence=(),
                )
                r_mod = s.call(mod_actor, v6_native.DECIDE, {"decision": d_mod}, "mod-priv-run")
                row_mod = s.settle(r_mod["aliases"]["local:n_mod_priv"])
                self.assertEqual(row_mod["status"], "SUCCEEDED")
                self.assertNotEqual(row_mod["job_id"], row_priv1["job_id"])

                # 2) Lead runs on pub_cif & hold_cif -> verify isolated, RUNNING, and active recipe holdout exclusions!
                d_pub = make_draft(
                    {
                        "op": "add_node",
                        "branch": row_priv1["branch_id"],
                        "node": "local:n_pub",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [pub_cif],
                        "parameters": {},
                        "question": "Public run",
                    },
                    {
                        "op": "add_node",
                        "branch": row_priv1["branch_id"],
                        "node": "local:n_hold",
                        "capability": "deposited-polymer-record-qc@3",
                        "inputs": [hold_cif],
                        "parameters": {},
                        "question": "Holdout run",
                    },
                    evidence=(),
                )
                r_pub = s.call(s.lead, v6_native.DECIDE, {"decision": d_pub}, "lead-pub-hold")
                row_pub = s.settle(r_pub["aliases"]["local:n_pub"])
                row_hold = s.settle(r_pub["aliases"]["local:n_hold"])

                # Isolated module -> ALWAYS returns []! (Open before synthetic join event)
                s.next_actor("run")
                iso = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Isolated check",
                        "expected_delivery": "Isolated QC",
                        "input_refs": [pub_cif],
                        "capabilities": ["deposited-polymer-record-qc@3"],
                        "communication": "isolated",
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2, "job_submissions": 2, "cpu_seconds": 120},
                        "operation_key": "open-mod-iso",
                    },
                    "open-mod-iso",
                )

                # Register an active recipe evaluation holdout targeting hold_cif via research_joins!
                rec_def = {
                    "schema": "gx.research-recipe/4",
                    "reference": "p22-hold-neg@1",
                    "title": "Holdout neg test",
                    "inputs": {"dev_in": {"kind": "run_input"}, "hold_in": {"kind": "run_input"}},
                    "steps": [
                        {"slot": "S_EVAL", "capability": "deposited-polymer-record-qc@3", "method_digest": "0" * 64,
                         "parameters": {}, "inputs": [{"input": "hold_in"}], "outputs": [], "depends_on": []},
                    ],
                    "decision_point": {"step": "S_EVAL", "output": "polymer-records.json"},
                    "evaluation": {"step": "S_EVAL", "holdout_input": "hold_in"},
                }
                rec_dig = ids.sha256_of_obj(rec_def)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT OR REPLACE INTO v6_saved_recipes(reference,digest,definition_json,source_run,sources_json) "
                        "VALUES(?,?,?,?,?)",
                        ("p22-hold-neg@1", rec_dig, ids.canonical_json(rec_def), s.run_id, "{}"),
                    )
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="research.join.registered",
                        actor=s.lead.thread,
                        subject_kind="research_join",
                        subject_id=s.run_id,
                        payload={
                            "key": "recipe-p22neg",
                            "revision": 1,
                            "goal_version": 1,
                            "instance": {
                                "recipe": "p22-hold-neg@1",
                                "digest": rec_dig,
                                "inputs": {"dev_in": pub_cif, "hold_in": hold_cif},
                                "modules": {},
                            },
                        },
                    )
                    # Also insert a synthetic RUNNING node on pub_cif to confirm RUNNING is NEVER surfaced!
                    s.conn.execute(
                        "UPDATE v6_nodes SET status='RUNNING' WHERE node_id=?", (row_pub["node_id"],)
                    )
                # RUNNING pub_cif excluded AND active holdout hold_cif excluded -> empty []!
                self.assertEqual(
                    v6_jobs.reusable_public_job_outputs(
                        s.conn, s.run_id, scope=f"module:{mid}", authorized_refs=[pub_cif, hold_cif],
                    ),
                    [],
                )
                # Restore pub_cif to SUCCEEDED -> pub_cif appears, hold_cif stays EXCLUDED!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_nodes SET status='SUCCEEDED' WHERE node_id=?", (row_pub["node_id"],))
                visible_reusables = v6_jobs.reusable_public_job_outputs(
                    s.conn, s.run_id, scope=f"module:{mid}", authorized_refs=[pub_cif, hold_cif],
                )
                self.assertEqual([x["node_id"] for x in visible_reusables], [row_pub["node_id"]])

                # Retracted primary source via v62_sources -> excluded from BOTH hints AND reuse adoption,
                # while the original artifact remains directly readable!
                pub_art = s.conn.execute("SELECT sha256, bytes FROM artifacts WHERE artifact_ref=?", (pub_cif,)).fetchone()
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO sources(source_id, namespace, status, kind, tier, title, version, accessed_at, "
                        "blob_artifact_ref, blob_sha256, bytes, media_type, license, license_basis, parser, "
                        "parser_version, text_coverage, segments_count, retraction_status, sha256, origin, created_at, updated_at) "
                        "VALUES('src_ret_pub', ?, 'RETRACTED', 'structure', 'T1', '1VYM', 1, '2026-01-01T00:00:00Z', "
                        "?, ?, ?, 'chemical/x-mmcif', 'CC0-1.0', 'declared', 'raw', '1', 'FULL', 1, 'RETRACTED', ?, 'uploaded', "
                        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                        (s.run_id, pub_cif, pub_art["sha256"], int(pub_art["bytes"]), pub_art["sha256"]),
                    )
                from gx_core.p0 import v62_sources
                self.assertIn(pub_cif, v62_sources.retracted_source_refs(s.conn, s.run_id))
                self.assertFalse(v6_jobs._completed_job_reusable(s.conn, row_pub["job_id"]))
                self.assertEqual(
                    v6_jobs.reusable_public_job_outputs(
                        s.conn, s.run_id, scope=f"module:{mid}", authorized_refs=[pub_cif, hold_cif],
                    ),
                    [],
                )
                # Original source artifact remains directly readable via gx_read_artifact!
                raw_read = s.call(s.lead, "gx_read_artifact", {"ref": pub_cif, "offset": 0}, "read-retracted-orig")
                self.assertIn("data_1VYM", raw_read.get("text") or raw_read.get("content") or str(raw_read))
                with store.transaction(s.conn):
                    s.conn.execute("DELETE FROM sources WHERE source_id='src_ret_pub'")
                self.assertEqual(
                    [x["node_id"] for x in v6_jobs.reusable_public_job_outputs(
                        s.conn, s.run_id, scope=f"module:{mid}", authorized_refs=[pub_cif, hold_cif],
                    )],
                    [row_pub["node_id"]],
                )

                # Isolated module -> ALWAYS returns []!
                self.assertEqual(
                    v6_jobs.reusable_public_job_outputs(
                        s.conn, s.run_id, scope=f"module:{iso['module_instance_id']}", authorized_refs=[pub_cif],
                    ),
                    [],
                )

                # disable_cross_node_reuse=True -> independent_node!
                m_disabled = {
                    "applicable_domain": {
                        "schema": "gx.science-domain/1",
                        "inputs": {"structure": {"media_types": ["chemical/x-mmcif"]}},
                        "randomness": {"mode": "deterministic"},
                        "gx.method_contract/1": {"disable_cross_node_reuse": True},
                    }
                }
                id_det = {"version": 2, "randomness": [{"mode": "deterministic"}], "program_sha256": "a" * 64}
                self.assertEqual(
                    v6_jobs._reuse_scope(
                        s.conn,
                        {"node_id": "n_dis", "run_id": s.run_id, "branch_id": row_pub["branch_id"], "spec_json": "{}"},
                        [pub_cif],
                        id_det,
                        method_manifest=m_disabled,
                    ),
                    {"independent_node": "n_dis"},
                )


if __name__ == "__main__":
    unittest.main()
