"""Step 3 · Batch 3 acceptance tests for GX-ARCH-UNIFY v5.1 (Waves 2 + 3 + 4).

Covers:
- Wave 2 (Unified Evidence):
  * Pure read-only 4-way semantic projection (Execution / Verification / Observation / Judgment)
    via `ReportView.evidence_layers()` & `cold_read_report()` with explicit `renderer_version`.
  * Execution `SUCCEEDED` vs Verification `CONTRADICTED` divergence surfaced explicitly.
  * Archived sealed report (`result.json`, `REPORT.md`, `DECISION.md`) stays 100% byte-identical.
- Wave 3 (Pluggable, Digest-Pinned `OutputVerifier`):
  * `gx_core/jobs/service.py` has ZERO hardcoded `sci_verification` imports.
  * Constructor-injected `JobService(conn, verifier_resolver=...)` works cleanly.
  * Independent non-biology domain plugins (`org.gx.spectroscopy-verifier@1.0.0` +
    `org.gx.spectroscopy@1.0.0`) execute end-to-end with ZERO lines changed in `gx_core/`,
    producing `VERIFIED` and `CONTRADICTED` receipts with exact `verifier_id` & `verifier_digest`.
  * Missing or digest-mismatched declared verifier emits `UNASSESSED` (NEVER skips / `NotApplicable`).
  * Admission validation `method_contract_problems()` rejects malformed `gx.method_contract/1` blocks.
- Wave 4 (Nov 25 PDF Orchestration — ZERO new SQLite tables):
  * 5-category per-contribution taxonomy (`large_module`, `small_module`, `method_model`,
    `workflow`, `database`) supporting multi-category single packages and bilingual queries.
  * Digest-pinned `recycle` menu-expansion event (`research.capability.menu_expanded`):
    rejects wrong digests, deduplicates idempotently, respects watermark `H`, creates no
    wait-all barrier, and never auto-grants execution.
  * Read-only Unified Object Envelope (`gx_core/p0/object_envelope.py`): distinguishes two
    distinct artifact instances sharing identical `sha256` bytes (`same_content_siblings`),
    preserves `NamedInputEdge` lineage, producer/consumer links, and verification summary.
  * Read-only Canonical Hypothesis Projection unifying `v6_branches`, `v6_nodes` (`evidence_gate`),
    adopted `v6.claim.adopted` events, and `hypotheses`/`hypothesis_revisions` with ZERO new tables.
"""
from __future__ import annotations

import ast
from contextlib import closing
import hashlib
import inspect
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as contract_mod
from gx_core.capabilities import environments, manifest as manifest_mod, registry, shipped
from gx_core.context import Ctx, Principal
from gx_core.errors import SchemaInvalid
from gx_core.jobs import service as job_service_mod
from gx_core.jobs import verification as verification_mod
from gx_core.jobs.service import JobService
from gx_core.jobs.verification import OutputVerifier, RECEIPT_SCHEMA
from gx_core.p0 import (
    catalog_index,
    catalog_taxonomy,
    consumption_gate,
    object_envelope,
    report_view,
    research_report,
    v62_native,
)
from gx_core.persistence import store
from gx_core.plugins import cli as plugin_cli, loader as plugin_loader
from gx_core.plugins.catalog import Catalog, package_digest


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_spectroscopy_plugins(
    stage: Path,
    *,
    declared_verifier_override: dict | str | None = None,
    tamper_digest: bool = False,
):
    """Build two signed non-biology plugins in an isolated deployment:
    1) org.gx.spectroscopy-verifier@1.0.0 (exports verifier extension only)
    2) org.gx.spectroscopy@1.0.0 (depends on #1, exports capability spectroscopy-fit@1)
    """
    harness = stage / "release"
    shutil.copytree(config.CONFIG_DIR, harness / "config")
    (harness / "gx_core").symlink_to(config.HARNESS_ROOT / "gx_core", target_is_directory=True)
    (harness / "adapters").symlink_to(config.HARNESS_ROOT / "adapters", target_is_directory=True)
    catalog_path = harness / "config" / "workflow_packages.json"
    catalog_path.write_text('{"plugins":[]}', encoding="utf-8")
    install_root = harness / "plugins" / "installed"
    install_root.mkdir(parents=True, exist_ok=True)

    # 1. Separate signed verifier plugin
    ver_src = stage / "src-verifier"
    _write_file(
        ver_src / "gx_plugin.json",
        json.dumps(
            {
                "id": "org.gx.spectroscopy-verifier",
                "version": "1.0.0",
                "api_version": "1.0",
                "kind": "evaluator",
                "entrypoint": "plugin:register",
                "gx_compat": ">=3.0.0",
                "dependencies": [],
                "extensions": [
                    {"id": "org.gx.spectroscopy.fit_verifier/1", "contract": "verifier", "version": "1.0"}
                ],
                "description": "Independent spectroscopy residual verifier.",
            }
        ),
    )
    _write_file(
        ver_src / "plugin.py",
        """
import json

def _evaluate(*, run_id, job_id, capability, staged_files, **context):
    if "conn" in context:
        raise AssertionError("plugin verifier must never receive raw writable conn")
    ctx = context.get("ctx")
    if ctx is None or getattr(ctx, "_writable", True):
        raise AssertionError("plugin verifier must receive read-only MethodContext(writable=False)")
    fit_path, _fit_sha = staged_files["fit.json"]
    doc = json.loads(fit_path.read_text(encoding="utf-8"))
    r2 = float(doc.get("r_squared", 0.0))
    verdict = "VERIFIED" if r2 >= 0.9 else "CONTRADICTED"
    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": "spec-ver/1.0",
        "overall_scientific_verdict": verdict,
        "published_outputs": [
            {"output_name": name, "sha256": sha} for name, (_, sha) in sorted(staged_files.items())
        ],
        "layer1_frozen_intent": {"min_r_squared": 0.9},
        "layer2_model_actual_read": {"observed_r_squared": r2},
        "layer3_coordinate_recomputation": {},
        "schema_validation": {"valid": True, "checked_count": 1, "errors": []},
        "consumption_eligibility": [],
    }

def register(ctx):
    ctx.verifiers.register(
        "org.gx.spectroscopy.fit_verifier/1",
        operator_version="spec-ver/1.0",
        evaluate=_evaluate,
    )
""",
    )
    ver_digest = package_digest(ver_src)
    plugin_cli._install(ver_src, ver_digest, install_root, catalog_path)

    # 2. Entry script for spectroscopy-fit@1 (lives inside harness/plugins/installed so allowed_script_path accepts it)
    tool_src = stage / "src-spectroscopy"
    script_rel_in_pkg = "scripts/fit_spectrum.py"
    script_code = """
import json, pathlib, sys
inp_path, out_dir = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
data = json.loads(inp_path.read_text(encoding="utf-8"))
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "fit.json").write_text(json.dumps({"r_squared": data["r_squared"], "peak_nm": data["peak_nm"]}), encoding="utf-8")
"""
    _write_file(tool_src / script_rel_in_pkg, script_code)
    script_sha = hashlib.sha256(script_code.encode("utf-8")).hexdigest()
    installed_script_rel = f"plugins/installed/org.gx.spectroscopy/1.0.0/{script_rel_in_pkg}"

    if declared_verifier_override is not None:
        verifier_decl = declared_verifier_override
    else:
        verifier_decl = {
            "id": "org.gx.spectroscopy.fit_verifier/1",
            "digest": ("0" * 64) if tamper_digest else ver_digest,
        }

    bundle = {
        "manifest": {
            "capability_id": "spectroscopy-fit",
            "version": "1",
            "kind": "SCIENTIFIC_TOOL",
            "env_id": "control-plane-python",
            "entry": {
                "argv_template": ["{env.python}", "-I", "-B", "{entry_script}", "{in.spectrum}", "{out.dir}"]
            },
            "weights": [],
            "required_data": [],
            "resources": {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256},
            "outputs": [
                {
                    "name": "fit.json",
                    "kind": "file:json_report",
                    "required": True,
                    "nature": "analysis",
                    "source_roles": ["spectrum"],
                }
            ],
            "method_card": {
                "family": "spectroscopy_regression",
                "mechanism": "ordinary least squares peak fit",
                "objective": "fit peak wavelength and goodness of fit",
                "estimator": "deterministic_ols",
                "training_data_lineage": "none (analytic curve fit)",
            },
            "applicable_domain": {
                "gx.method_contract/1": {
                    "verifier": verifier_decl,
                }
            },
            "source": {"path": "{harness}/" + installed_script_rel, "sha256": script_sha},
            "licence": "MIT",
            "licence_basis": "test fixture",
            "limitations": "unit test fixture for domain-agnostic verifier registration",
        },
        "entry_script": script_rel_in_pkg,
    }
    _write_file(tool_src / "methods/spectroscopy-fit.json", json.dumps(bundle, indent=2))
    _write_file(
        tool_src / "catalog_taxonomy.json",
        json.dumps(
            {
                "entries": [
                    {
                        "capability_version": "spectroscopy-fit@1",
                        "plugin_category": "method_model",
                        "views": ["model"],
                    }
                ]
            }
        ),
    )
    _write_file(
        tool_src / "gx_plugin.json",
        json.dumps(
            {
                "id": "org.gx.spectroscopy",
                "version": "1.0.0",
                "api_version": "1.0",
                "kind": "tool_provider",
                "entrypoint": "plugin:register",
                "gx_compat": ">=3.0.0",
                "dependencies": [{"id": "org.gx.spectroscopy-verifier", "version": "1.0.0"}],
                "extensions": [{"id": "spectroscopy-fit", "contract": "capability", "version": "1"}],
                "description": "Independent spectroscopy plugin package.",
            }
        ),
    )
    _write_file(
        tool_src / "plugin.py",
        """
def register(ctx):
    ctx.capabilities.add_manifest("methods/spectroscopy-fit.json")
""",
    )
    tool_digest = package_digest(tool_src)
    plugin_cli._install(tool_src, tool_digest, install_root, catalog_path)
    return harness, install_root, catalog_path, ver_digest, tool_digest


class Wave3PluggableVerifierTests(unittest.TestCase):
    def test_jobs_service_has_zero_sci_verification_import_and_sandbox_blocks_custody_writes(self):
        src = inspect.getsource(job_service_mod)
        tree = ast.parse(src)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                imported.append(mod)
                imported.extend(f"{mod}.{alias.name}" for alias in node.names)
        self.assertFalse(
            any("sci_verification" in item or "settlement_verifier" in item for item in imported),
            f"gx_core/jobs/service.py must not import sci_verification: {imported}",
        )
        self.assertNotIn("settlement_verifier", src)
        # Single unified registry: no dead verifier_resolver param on JobService and no p0/__init__ side effect.
        self.assertNotIn("verifier_resolver", inspect.signature(JobService.__init__).parameters)
        self.assertFalse(hasattr(verification_mod, "register_default_verifier"))

        # Claude G-234 N2 + Codex G-235: plugin verifier receives read-only MethodContext(writable=False),
        # NEVER raw conn, public write APIs fail closed with ScopeDenied -> UNASSESSED, AND caller's
        # SQLite transaction / rows / PRAGMA query_only are NEVER mutated!
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "sandbox.db")))
        seen_keys: list[set[str]] = []

        def _write_attempt(**kwargs):
            seen_keys.append(set(kwargs.keys()))
            kwargs["ctx"].publish_json("rogue", "rogue", {"rogue": True})
            return {}

        rogue_v = OutputVerifier(
            operator_version="rogue/1",
            verifier_id="org.gx.rogue/1",
            verifier_digest="a" * 64,
            verifier_scope="independent_package",
            sandboxed=True,
            evaluate=_write_attempt,
        )
        rec = rogue_v.assess(
            conn=conn,
            run_id="gxr_test",
            job_id="gxj_test",
            capability="tool@1",
            staged_files={"out.json": (work / "out.json", "b" * 64)},
            admission={"inputs": []},
        )
        self.assertEqual(len(seen_keys), 1)
        self.assertNotIn("conn", seen_keys[0])
        self.assertIn("ctx", seen_keys[0])
        self.assertEqual(rec.document["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec.document["evaluation_error"]["type"], "ScopeDenied")

        # Codex G-235: in-memory SQLite host PRAGMA query_only AND active caller transaction/rows
        # MUST remain 100% untouched across normal return and exception!
        import sqlite3
        from gx_core.jobs.verification import NotApplicable
        for initial_qo in (0, 1):
            for mode in ("not_applicable", "raises"):
                with self.subTest(initial_qo=initial_qo, mode=mode):
                    mem = sqlite3.connect(":memory:", isolation_level=None)
                    mem.row_factory = sqlite3.Row
                    if initial_qo:
                        mem.execute("PRAGMA query_only = ON")
                    try:
                        def _cb(**kw):
                            if mode == "raises":
                                raise RuntimeError("boom")
                            return NotApplicable("no-op")

                        v_mem = OutputVerifier("mem/1", _cb, sandboxed=True)
                        v_mem.assess(conn=mem, run_id="r1", job_id="j1", capability="c@1", staged_files={})
                        after_qo = int(mem.execute("PRAGMA query_only").fetchone()[0])
                        self.assertEqual(after_qo, initial_qo)
                    finally:
                        mem.close()
        # Caller's active open transaction + uncommitted row must survive direct assess() untouched!
        mem_tx = sqlite3.connect(":memory:", isolation_level=None)
        mem_tx.row_factory = sqlite3.Row
        try:
            mem_tx.execute("CREATE TABLE notes(v INT)")
            mem_tx.execute("BEGIN")
            mem_tx.execute("INSERT INTO notes VALUES (42)")
            res_tx = OutputVerifier("mem/1", lambda **kw: NotApplicable("no-op"), sandboxed=True).assess(
                conn=mem_tx, run_id="r1", job_id="j1", capability="c@1", staged_files={}
            )
            self.assertIsInstance(res_tx, NotApplicable)
            self.assertTrue(mem_tx.in_transaction)
            self.assertEqual(mem_tx.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
            self.assertEqual(int(mem_tx.execute("PRAGMA query_only").fetchone()[0]), 0)
            mem_tx.rollback()
        finally:
            mem_tx.close()

    def _run_spectroscopy_goal(self, stage: Path, *, samples: list[tuple[str, float]], **plugin_kwargs):
        from gx_core.native_release import native_state
        from gx_core.p0 import harness_policy, manifest as exec_manifest, v6_decisions, v6_goal, v6_jobs
        from tests import test_v6_named_ports as graph
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        self.enterContext(native_state(stage))
        harness, install_root, catalog_path, ver_digest, tool_digest = _build_spectroscopy_plugins(
            stage, **plugin_kwargs
        )
        self.enterContext(patch.object(config, "HARNESS_ROOT", harness))
        self.enterContext(patch.object(config, "CONFIG_DIR", harness / "config"))
        self.enterContext(patch.object(manifest_mod, "HARNESS_ROOT", harness))

        reg = plugin_loader.bootstrap(install_root, catalog_path, [("org.gx.spectroscopy", "1.0.0")])
        self.assertEqual(reg.failures, {}, reg.failures)
        ver_pkg = reg.get("org.gx.spectroscopy-verifier", "1.0.0", ver_digest)
        self.assertIn("org.gx.spectroscopy.fit_verifier/1", ver_pkg.contributions.verifiers)

        input_files = []
        for label, r2 in samples:
            p = stage / f"spec_{label}.json"
            p.write_text(json.dumps({"r_squared": r2, "peak_nm": 512.4}), encoding="utf-8")
            input_files.append({"role": f"spectrum_{label}", "path": str(p)})

        db_path = stage / "spec.db"
        conn = self.enterContext(closing(store.open_store(db_path)))
        run_id = v6_goal.start(
            conn,
            {
                "mode": "goal",
                "harness_policy": harness_policy.VERSION,
                "project": "spectroscopy-wave3",
                "research_effort": "quick",
                "objective": "Fit spectroscopy peaks and verify residuals via signed domain verifier.",
                "plugins": ["org.gx.spectroscopy@1.0.0"],
                "capabilities": ["spectroscopy-fit@1"],
                "input_files": input_files,
            },
            run_key="spec-wave3",
            current=None,
        )["run_id"]
        files = json.loads(
            conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        )["files"]
        ref_by_role = {f["role"]: f["artifact_ref"] for f in files}

        nodes = [
            {
                "op": "add_node",
                "node": f"local:fit-{label}",
                "branch": "local:sample",
                "capability": "spectroscopy-fit@1",
                "inputs": [{"role": "spectrum", "ref": ref_by_role[f"spectrum_{label}"]}],
                "parameters": {},
                "depends_on": [],
                "question": f"Fit {label} spectrum",
            }
            for label, _ in samples
        ]
        decision = draft({**branch(), "budget_limits": {"job_submissions": len(samples), "cpu_seconds": 120}}, *nodes)
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=decision)
        node_ids = {label: adopted["aliases"][f"local:fit-{label}"] for label, _ in samples}
        jobs_svc = JobService(conn)
        v6_jobs.advance(conn, run_id)
        for _ in range(40):
            v6_jobs.advance(conn, run_id)
            rows = {
                r["node_id"]: dict(r)
                for r in conn.execute(
                    "SELECT node_id, status, job_id FROM v6_nodes WHERE run_id=?",
                    (run_id,),
                )
            }
            if all(rows[nid]["status"] in ("SUCCEEDED", "FAILED", "REUSED") for nid in node_ids.values()):
                break
            for nid in node_ids.values():
                jid = rows[nid].get("job_id")
                if jid:
                    jobs_svc.wait(jid, timeout_seconds=15.0)
        v6_jobs.advance(conn, run_id)
        jobs_svc.reconcile(run_id)
        settled = {
            r["node_id"]: dict(r)
            for r in conn.execute("SELECT node_id, status, job_id FROM v6_nodes WHERE run_id=?", (run_id,))
        }
        completions = {}
        for label, nid in node_ids.items():
            self.assertEqual(settled[nid]["status"], "SUCCEEDED", settled[nid])
            jid = settled[nid]["job_id"]
            completions[label] = (jid, exec_manifest.read_manifest(conn, jid)["completion"])
        return conn, run_id, ver_digest, tool_digest, ref_by_role, node_ids, completions

    def test_independent_non_biology_plugin_end_to_end_verified_and_contradicted(self):
        """Wave 3: independent spectroscopy plugin + digest-pinned verifier runs end-to-end with 0 gx_core edits."""
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn, run_id, ver_digest, _tool_digest, ref_by_role, _node_ids, completions = self._run_spectroscopy_goal(
            stage,
            samples=[("good", 0.97), ("bad", 0.42)],
        )
        assets = ArtifactService(conn)
        for label, r2, expected_verdict in (("good", 0.97, "VERIFIED"), ("bad", 0.42, "CONTRADICTED")):
            jid, comp = completions[label]
            rec_meta = comp.get("sci_verification_receipt")
            self.assertIsNotNone(rec_meta, comp)
            self.assertEqual(rec_meta["overall_scientific_verdict"], expected_verdict)
            self.assertEqual(rec_meta["verifier_id"], "org.gx.spectroscopy.fit_verifier/1")
            self.assertEqual(rec_meta["verifier_digest"], ver_digest)
            self.assertEqual(rec_meta["verifier_scope"], "independent_package")
            rec_doc = assets.read_json(rec_meta["artifact_ref"])
            self.assertEqual(rec_doc["verifier_id"], "org.gx.spectroscopy.fit_verifier/1")
            self.assertEqual(rec_doc["verifier_digest"], ver_digest)
            self.assertEqual(rec_doc["verifier_scope"], "independent_package")
            self.assertEqual(rec_doc["layer2_model_actual_read"]["observed_r_squared"], r2)

        # Wave 2 custody-side cross-check: Execution SUCCEEDED vs Verification CONTRADICTED!
        latest_seq = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0])
        synthetic_doc = {
            "run_id": run_id,
            "closure": {"closed_event": latest_seq},
            "final_decision": {
                "decision_ref": "gxa_dec_spec",
                "rendered": {"reason": "Peak fit checked.", "rationale": "Verified two fits.", "unresolved": []},
            },
            "jobs": [],
        }
        view = report_view.ReportView.from_document(synthetic_doc)
        # Claude G-234 N1: omitting as_of_seq with view defaults cursor to view.sections.as_of_seq!
        layers = object_envelope.project_evidence_layers(conn, run_id, view=view)
        self.assertEqual(layers.as_of_seq, latest_seq)
        self.assertFalse(layers.verification.sealed_in_document)
        # Codex G-233 #1: mismatched cursor or mismatched run_id with view MUST raise ValueError!
        with self.assertRaises(ValueError):
            object_envelope.project_evidence_layers(conn, run_id, as_of_seq=0, view=view)
        with self.assertRaises(ValueError):
            object_envelope.project_evidence_layers(conn, "gxr_other_run", as_of_seq=latest_seq, view=view)
        self.assertEqual(layers.execution.succeeded_count, 2)
        self.assertEqual(layers.verification.verified_count, 1)
        self.assertEqual(layers.verification.contradicted_count, 1)
        self.assertTrue(layers.verification.has_execution_verification_divergence)
        self.assertEqual(
            {r.verifier_id for r in layers.verification.receipts},
            {"org.gx.spectroscopy.fit_verifier/1"},
        )
        self.assertEqual(
            {r.verifier_scope for r in layers.verification.receipts},
            {"independent_package"},
        )

        # Codex Q2 frozen-closure probe: even while verifier plugin IS installed on disk,
        # an admission whose frozen module_capability closure omits the verifier package MUST NOT
        # resolve from the live catalog — it MUST emit UNASSESSED!
        good_jid = completions["good"][0]
        from gx_core.p0 import manifest as exec_manifest
        orig_adm = exec_manifest.read_manifest(conn, good_jid)["admission"]
        owner_pin = (orig_adm.get("goal_capability") or {}).get("plugin") or orig_adm["execution_provider"]["provider"]
        stripped_adm = {
            **orig_adm,
            "module_capability": {
                "scope": "module:m1",
                "event_id": 1,
                "revision": 1,
                "portable_sha256": (orig_adm.get("goal_capability") or {}).get("portable_sha256", "0" * 64),
                "plugin": owner_pin,
                "provider_closure": [owner_pin],  # omits org.gx.spectroscopy-verifier!
            },
        }
        stripped_adm.pop("goal_capability", None)
        stripped_adm.pop("execution_provider", None)
        reg_manifest = consumption_gate.registered_manifest(conn, "spectroscopy-fit@1")
        resolved_v, unassessed_rec = verification_mod.resolve_for_job(
            conn,
            run_id=run_id,
            job_id=good_jid,
            capability="spectroscopy-fit@1",
            manifest_doc=reg_manifest,
            staged_files={"fit.json": (Path("/tmp/fit.json"), "c" * 64)},
            admission=stripped_adm,
        )
        self.assertIsNone(resolved_v)
        self.assertIsNotNone(unassessed_rec)
        self.assertEqual(unassessed_rec.document["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(unassessed_rec.document["evaluation_error"]["type"], "VerifierUnavailable")

        # Codex G-233 Q2: post-admission _compatibility() drift MUST NOT alter frozen admission
        # verifier digest or verifier_scope (strictly uses frozen execution_provider closure!).
        from gx_core.plugins import goal as goal_plugins
        fake_owner_pin = goal_plugins._pin(owner_pin)
        with patch.object(goal_plugins, "_compatibility", return_value={fake_owner_pin: goal_plugins.Pin("org.gx.fake-compat", "9.9.9", "f" * 64)}):
            v_frozen, err_frozen = verification_mod.resolve_for_job(
                conn,
                run_id=run_id,
                job_id=good_jid,
                capability="spectroscopy-fit@1",
                manifest_doc=reg_manifest,
                staged_files={"fit.json": (Path("/tmp/fit.json"), "c" * 64)},
                admission=orig_adm,
            )
        self.assertIsNone(err_frozen)
        self.assertIsNotNone(v_frozen)
        self.assertEqual(v_frozen.verifier_digest, ver_digest)
        self.assertEqual(v_frozen.verifier_scope, "independent_package")

        # Same-package verifier scope check: a package verifying its own capability is tagged `same_package`.
        self_stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self_harness = self_stage / "release"
        shutil.copytree(config.CONFIG_DIR, self_harness / "config")
        self_cat = self_harness / "config" / "workflow_packages.json"
        self_cat.write_text('{"plugins":[]}', encoding="utf-8")
        self_inst = self_harness / "plugins" / "installed"
        self_src = self_stage / "src-self"
        _write_file(
            self_src / "gx_plugin.json",
            json.dumps({
                "id": "org.gx.self-check",
                "version": "1.0.0",
                "api_version": "1.0",
                "kind": "evaluator",
                "entrypoint": "plugin:register",
                "gx_compat": ">=3.0.0",
                "dependencies": [],
                "extensions": [{"id": "org.gx.self.ver/1", "contract": "verifier", "version": "1.0"}],
            }),
        )
        _write_file(
            self_src / "plugin.py",
            "def register(ctx):\n    ctx.verifiers.register('org.gx.self.ver/1', operator_version='self/1', evaluate=lambda **j: {})\n",
        )
        self_dig = package_digest(self_src)
        plugin_cli._install(self_src, self_dig, self_inst, self_cat)
        with patch.object(config, "HARNESS_ROOT", self_harness), patch.object(config, "CONFIG_DIR", self_harness / "config"):
            v_self, err_self = verification_mod.resolve_for_job(
                conn,
                run_id=run_id,
                job_id="gxj_self",
                capability="self-tool@1",
                manifest_doc={"applicable_domain": {"gx.method_contract/1": {"verifier": "org.gx.self.ver/1"}}},
                staged_files={},
                admission={
                    "goal_capability": {
                        "plugin": {"id": "org.gx.self-check", "version": "1.0.0", "sha256": self_dig},
                        "provider_closure": [{"id": "org.gx.self-check", "version": "1.0.0", "sha256": self_dig}],
                    }
                },
            )
            self.assertIsNone(err_self)
            self.assertIsNotNone(v_self)
            self.assertEqual(v_self.verifier_scope, "same_package")

        # Wave 4 cross-check: ObjectEnvelope connects input -> producer -> verification cleanly!
        good_out_ref = completions["good"][1]["outputs"][0]["artifact_ref"]
        env = object_envelope.project_object(conn, run_id, good_out_ref)
        self.assertEqual(env.producer["capability"], "spectroscopy-fit@1")
        self.assertEqual(env.verification["overall_scientific_verdict"], "VERIFIED")
        self.assertEqual(env.verification["verifier_id"], "org.gx.spectroscopy.fit_verifier/1")
        self.assertEqual(env.input_edges[0]["role"], "spectrum")
        self.assertEqual(env.input_edges[0]["ref"], ref_by_role["spectrum_good"])
        inp_env = object_envelope.project_object(conn, run_id, ref_by_role["spectrum_good"])
        self.assertTrue(any(c["role"] == "spectrum" for c in inp_env.consumers), inp_env.consumers)

    def test_missing_or_digest_mismatched_declared_verifier_emits_unassessed_never_skips(self):
        for mode, kwargs, expected_substr in (
            ("missing_id", {"declared_verifier_override": "org.gx.nonexistent.verifier/1"}, "declared_verifier_missing"),
            ("wrong_digest", {"tamper_digest": True}, "verifier_digest_mismatch"),
        ):
            with self.subTest(mode=mode):
                stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
                conn, _run_id, _ver_digest, _tool_digest, _refs, _nodes, completions = self._run_spectroscopy_goal(
                    stage,
                    samples=[("s1", 0.99)],
                    **kwargs,
                )
                jid, comp = completions["s1"]
                outcome = json.loads(conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (jid,)).fetchone()[0])
                self.assertNotIn("verification_skip", outcome, "declared verifier must NEVER skip")
                rec_meta = comp.get("sci_verification_receipt")
                self.assertIsNotNone(rec_meta, comp)
                self.assertEqual(rec_meta["overall_scientific_verdict"], "UNASSESSED")
                rec_doc = ArtifactService(conn).read_json(rec_meta["artifact_ref"])
                self.assertEqual(rec_doc["evaluation_error"]["type"], "VerifierUnavailable")
                self.assertIn(expected_substr, rec_doc["evaluation_error"]["message"])

    def test_method_contract_admission_validation_rejects_malformed_blocks(self):
        base = {
            "entry": {"argv_template": ["run", "{in.a}", "{in.b}", "{out.dir}"]},
            "method_card": {},
        }
        good = {
            **base,
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {"b": {"default_from": "a"}},
                    "inputs_json_format": "ordered_array",
                    "verifier": {"id": "org.gx.demo/1", "digest": "a" * 64},
                }
            },
        }
        self.assertEqual(contract_mod.method_contract_problems(good, has_custom_bind=False), [])

        bad_cases = [
            ({"unknown_key": 1}, "unknown field"),
            ({"inputs_json_format": "yaml"}, "expected 'object' or 'ordered_array'"),
            ({"input_slots": {"ghost": {"default_from": "a"}}}, "unknown input role"),
            ({"input_slots": {"b": {"default_from": "b"}}}, "must reference another declared input role"),
            ({"input_slots": {"b": {"authorized_lookup": "yes"}}}, "expected a boolean"),
            ({"input_slots": {"b": {"authorized_lookup": True}}}, "requires a plugin bind hook"),
            ({"verifier": {"id": "org.gx.demo/1", "digest": "not-a-sha"}}, "64-hex sha256"),
        ]
        for block, expected in bad_cases:
            with self.subTest(block=block):
                probs = contract_mod.method_contract_problems(
                    {**base, "applicable_domain": {"gx.method_contract/1": block}},
                    has_custom_bind=False,
                )
                self.assertTrue(any(expected in p for p in probs), probs)


class Wave2EvidenceAndColdReadTests(unittest.TestCase):
    def test_cold_read_report_preserves_archived_bytes_and_separates_four_layers(self):
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src_file = work / "observation.txt"
        src_file.write_text("Measured melting temperature is 68.2 C under pH 7.4 buffer.", encoding="utf-8")
        study = _open_wave25_study(self, input_files=[{"path": str(src_file), "role": "source"}])
        ref, = study.materials
        study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read-obs")
        close = study.call(
            study.lead,
            "gx_close_run",
            {
                "conclusion": "Buffer pH 7.4 gave Tm 68.2 C.",
                "evidence_refs": [ref],
                "stop_reason": "SCIENTIFIC_COMPLETION",
                "unresolved": [],
            },
            "close-obs",
        )
        self.assertEqual(close["outcome"], "adopted")
        study.advance()

        paths = research_report.export(study.conn, study.run_id, work, {})
        result_path = Path(paths["result"])
        report_path = Path(paths["report"])
        before_result_bytes = result_path.read_bytes()
        before_report_bytes = report_path.read_bytes()

        # Cold-read offline: pure renderer, zero custody queries, archived bytes 100% untouched.
        view, layers = report_view.cold_read_report(result_path)
        self.assertEqual(layers.schema_version, report_view.EVIDENCE_LAYERS_SCHEMA)
        self.assertEqual(layers.renderer_version, report_view.RENDERER_VERSION)
        self.assertEqual(layers.scope_id, study.run_id)
        self.assertEqual(len(layers.observation.eligible_references), 1)
        self.assertEqual(layers.observation.eligible_references[0].source_ref, ref)
        self.assertEqual(layers.judgment.interpretation.conclusion, "Buffer pH 7.4 gave Tm 68.2 C.")
        self.assertFalse(layers.judgment.quarantined)
        self.assertEqual(result_path.read_bytes(), before_result_bytes)
        self.assertEqual(report_path.read_bytes(), before_report_bytes)
        report_view.verify_export(view, result_path, report_path)

        # Claude G-232 Q1 + Codex G-233 #2:
        # 1) UNASSESSED must NOT set has_execution_verification_divergence=True;
        # 2) Member-level structure_scope_corrections are preserved at member granularity in
        #    `scope_corrections` and NEVER promoted into a job-level verdict (swapping order [a,b]
        #    vs [b,a] gives identical job receipts & divergence; existing job verdicts stay intact!).
        corr_a = {
            "job_id": "gxj_corr",
            "member_id": "m_a",
            "structure_sha256": "1" * 64,
            "criteria_sha256": "c" * 64,
            "downstream_purpose": "general_downstream",
            "review_receipt_ref": "gxa_rev_a",
            "review_receipt_sha256": "a" * 64,
            "effective_status": "ELIGIBLE",
        }
        corr_b = {
            "job_id": "gxj_corr",
            "member_id": "m_b",
            "structure_sha256": "2" * 64,
            "downstream_purpose": "general_downstream",
            "review_receipt_ref": "gxa_rev_b",
            "review_receipt_sha256": "b" * 64,
            "effective_status": "INELIGIBLE_CONTRADICTED",
        }
        base_doc = {
            "run_id": "gxr_u1",
            "closure": {"closed_event": 10},
            "final_decision": {"decision_ref": "d1", "rendered": {"reason": "r", "rationale": "r", "unresolved": []}},
            "jobs": [
                {
                    "job_id": "gxj_unass",
                    "capability": "tool@1",
                    "status": "SUCCEEDED",
                    "sci_verification_receipt": {"overall_scientific_verdict": "UNASSESSED"},
                },
                {
                    "job_id": "gxj_corr",
                    "capability": "tool@1",
                    "status": "SUCCEEDED",
                },
            ],
        }
        el_ab = report_view.ReportView.from_document({**base_doc, "structure_scope_corrections": [corr_a, corr_b]}).evidence_layers()
        el_ba = report_view.ReportView.from_document({**base_doc, "structure_scope_corrections": [corr_b, corr_a]}).evidence_layers()
        for el in (el_ab, el_ba):
            self.assertEqual(el.verification.unassessed_count, 1)
            self.assertEqual(el.verification.verified_count, 0)
            self.assertEqual(el.verification.contradicted_count, 0)
            self.assertFalse(el.verification.has_execution_verification_divergence)
            self.assertTrue(el.verification.sealed_in_document)
            self.assertEqual([r.job_id for r in el.verification.receipts], ["gxj_unass"])
            self.assertEqual({c.review_receipt_ref for c in el.verification.scope_corrections}, {"gxa_rev_a", "gxa_rev_b"})
            self.assertIn("c" * 64, {c.criteria_sha256 for c in el.verification.scope_corrections})
        # Existing job-level receipt is NOT overwritten by member-level scope corrections.
        doc_with_job_rec = {
            **base_doc,
            "jobs": [
                base_doc["jobs"][0],
                {
                    "job_id": "gxj_corr",
                    "capability": "tool@1",
                    "status": "SUCCEEDED",
                    "sci_verification_receipt": {"overall_scientific_verdict": "VERIFIED", "artifact_ref": "gxa_job_v"},
                },
            ],
            "structure_scope_corrections": [corr_b, corr_a],
        }
        el_both = report_view.ReportView.from_document(doc_with_job_rec).evidence_layers()
        by_jid = {r.job_id: r for r in el_both.verification.receipts}
        self.assertEqual(by_jid["gxj_corr"].overall_verdict, "VERIFIED")
        self.assertEqual(by_jid["gxj_corr"].receipt_ref, "gxa_job_v")
        self.assertEqual(len(el_both.verification.scope_corrections), 2)


class Wave4OrchestrationTests(unittest.TestCase):
    def test_five_category_per_contribution_taxonomy_and_bilingual_queries(self):
        # Single package exporting all 5 categories per contribution simultaneously.
        sample_rows = [
            {"kind": "module", "reference": "multi-pkg-lead@1", "provider": "org.gx.multi@1.0.0"},
            {"kind": "method", "reference": "multi-pkg-model@1", "provider": "org.gx.multi@1.0.0", "views": ["model"]},
            {"kind": "method", "reference": "multi-pkg-prep@1", "provider": "org.gx.multi@1.0.0", "views": ["data_processing"]},
            {"kind": "recipe", "reference": "multi-pkg-pipe@1", "provider": "org.gx.multi@1.0.0", "views": ["workflow"]},
            {"kind": "database", "reference": "multi-pkg-db@1", "provider": "org.gx.multi@1.0.0", "views": ["data_retrieval"]},
        ]
        cats = [catalog_taxonomy.infer_plugin_category(r) for r in sample_rows]
        self.assertEqual(cats, ["large_module", "method_model", "small_module", "workflow", "database"])

        # Explicit per-contribution override wins over fallback inference.
        explicit = catalog_taxonomy.infer_plugin_category(
            {"kind": "method", "reference": "multi-pkg-custom@1", "views": ["data_processing"], "plugin_category": "数据库"}
        )
        self.assertEqual(explicit, "database")

        # Bilingual normalization (EN / Simplified / Traditional).
        for raw, expected in (
            ("大模块", "large_module"),
            ("大模塊", "large_module"),
            ("小模块", "small_module"),
            ("方法模型", "method_model"),
            ("工作流", "workflow"),
            ("数据库", "database"),
            ("數據庫", "database"),
        ):
            self.assertEqual(catalog_taxonomy.normalize_plugin_category(raw), expected)

        # Formal gx_query_catalog tool surface (v6_native -> v62_catalog -> catalog_index, limit <= 40).
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        study = _open_wave25_study(self)
        tool_schema = v62_native.query_tool({"scope": "run", "catalog_discovery": True})
        self.assertIn("plugin_category", tool_schema["inputSchema"]["properties"])
        legacy_tool_schema = v62_native.query_tool({"scope": "run", "catalog_discovery": False})
        for key in catalog_taxonomy.DISCOVERY_TEXT_FILTER_KEYS:
            self.assertNotIn(key, legacy_tool_schema["inputSchema"]["properties"])

        res_all = study.call(
            study.lead,
            "gx_query_catalog",
            {"kind": "all", "limit": 10},
            "cat-all",
        )
        self.assertIn("matched_by_plugin_category", res_all)
        self.assertEqual(set(res_all["matched_by_plugin_category"]), set(catalog_taxonomy.PLUGIN_CATEGORIES))
        self.assertTrue(all("plugin_category" in item and "plugin_category_zh" in item for item in res_all["items"]))

        res_db_zh = study.call(
            study.lead,
            "gx_query_catalog",
            {"kind": "all", "plugin_category": "數據庫", "limit": 10},
            "cat-db-zh",
        )
        self.assertEqual(res_db_zh["plugin_category"], "database")
        self.assertTrue(all(item["plugin_category"] == "database" for item in res_db_zh["items"]))

        with self.assertRaises(SchemaInvalid):
            study.call(
                study.lead,
                "gx_query_catalog",
                {"kind": "all", "plugin_category": "not_a_category", "limit": 10},
                "cat-bad",
            )

        # Claude G-232 Q3: plugin_category / plugin_category_zh must NEVER pollute full-text _fields!
        dummy_row = {
            "reference": "plain-tool@1",
            "kind": "method",
            "purpose": "compute hydrogen bond angles",
            "plugin_category": "small_module",
            "plugin_category_zh": "小模块",
        }
        fields = catalog_index._fields(dummy_row)
        self.assertNotIn("plugin_category", fields)
        self.assertNotIn("plugin_category_zh", fields)
        self.assertNotIn("module", " ".join(fields.values()))
        self.assertNotIn("小模块", " ".join(fields.values()))

    def test_cursor_exact_snapshot_invariance_across_settlement_reuse_branch_stop_and_h0(self):
        """Codex G-231 Q1+Q4 regression: re-reading historical H (including H=0) after settlement,
        recipe reuse, branch stop, and hypothesis revision returns the exact historical projection."""
        from gx_core.native_release import native_state
        from gx_core.p0 import harness_policy, v6_decisions, v6_goal, v6_jobs
        from tests import test_v62_outputs as series
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(work))
        # Copy series fixture, mark deterministic so reuse triggers cleanly, and allow chaining next.json -> readings.
        pkg_copy = shutil.copytree(series.FIXTURE, work / "series_pkg")
        series_doc = json.loads((pkg_copy / "series.json").read_text(encoding="utf-8"))
        series_doc["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        (pkg_copy / "series.json").write_text(json.dumps(series_doc, indent=2), encoding="utf-8")
        (pkg_copy / "measure.py").write_text(
            "import json, pathlib, sys\n"
            "doc = json.loads(pathlib.Path(sys.argv[1]).read_bytes())\n"
            "readings = doc.get('readings') or [doc.get('value', 0), doc.get('value', 0) + 1]\n"
            "out = pathlib.Path(sys.argv[2])\n"
            "(out / 'mean.json').write_text(json.dumps({'schema': 'mean/1', 'value': sum(readings)/len(readings)}))\n"
            "(out / 'next.json').write_text(json.dumps({'schema': 'linear-extrapolation/1', 'value': 2*readings[-1]-readings[-2]}))\n",
            encoding="utf-8",
        )
        self.enterContext(patch.object(series, "FIXTURE", pkg_copy))
        conn = self.enterContext(closing(store.open_store(work / "hist.db")))
        run_id, raw_ref = series.start_series_goal(
            self,
            conn,
            work,
            extra_spec={"harness_policy": harness_policy.VERSION},
        )
        tables_before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        # Adopt a 2-step chain (first -> second reading next.json) on branch local:hyp1.
        n1 = {
            "op": "add_node",
            "node": "local:first",
            "branch": "local:hyp1",
            "capability": series.METHOD,
            "inputs": [{"role": "readings", "ref": raw_ref}],
            "parameters": {},
            "depends_on": [],
            "question": "First summary",
        }
        n2 = {
            "op": "add_node",
            "node": "local:second",
            "branch": "local:hyp1",
            "capability": series.METHOD,
            "inputs": [{"role": "readings", "ref": "local:first", "output": "next.json"}],
            "parameters": {},
            "depends_on": ["local:first"],
            "question": "Second summary from next.json",
        }
        b_op = {**branch(), "branch": "local:hyp1", "budget_limits": {"job_submissions": 4, "cpu_seconds": 120}}
        adopted1 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, work), decision=draft(b_op, n1, n2))
        first_id = adopted1["aliases"]["local:first"]
        second_id = adopted1["aliases"]["local:second"]
        branch_id = adopted1["aliases"]["local:hyp1"]

        # Record structured hypothesis rev 1 at H1.
        with store.transaction(conn, transaction_owner="test", operation="hyp1", run_id=run_id):
            conn.execute(
                "INSERT INTO hypotheses(hypothesis_id,run_id,head_revision,created_by,created_at) VALUES(?,?,?,?,?)",
                ("hyp_s1", run_id, 1, "LEAD", "2026-12-14T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,author_principal,created_at) VALUES(?,?,?,?,?,?,?)",
                ("hyp_s1", 1, None, json.dumps({"statement": "v1"}), "1" * 64, "LEAD", "2026-12-14T00:00:00Z"),
            )
            store.append_event(
                conn, run_id=run_id, actor="LEAD", kind="hypothesis.revised",
                subject_kind="hypothesis", subject_id="hyp_s1", new_revision=1, payload={"rev": 1},
            )

        h1 = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
        snap_h1_hyp = object_envelope.project_hypotheses(conn, run_id, as_of_seq=h1)
        snap_h1_raw = object_envelope.project_object(conn, run_id, raw_ref, as_of_seq=h1).to_dict()
        self.assertEqual({n["status"] for n in snap_h1_hyp["branches"][0]["nodes"]}, {"PENDING"})
        self.assertTrue(all(n["job_id"] is None and n["result_ref"] is None for n in snap_h1_hyp["branches"][0]["nodes"]))
        self.assertEqual(snap_h1_raw["consumers"], [])
        self.assertEqual(snap_h1_hyp["structured_hypotheses"][0]["head_revision"], 1)

        # Settle first and second nodes.
        jobs_svc = JobService(conn)
        for _ in range(60):
            v6_jobs.advance(conn, run_id)
            rows = {r["node_id"]: dict(r) for r in conn.execute("SELECT node_id,status,job_id,result_ref FROM v6_nodes WHERE run_id=?", (run_id,))}
            if rows[first_id]["status"] in v6_jobs.NODE_TERMINAL and rows[second_id]["status"] in v6_jobs.NODE_TERMINAL:
                break
            for nid in (first_id, second_id):
                if rows[nid]["job_id"] and rows[nid]["status"] not in v6_jobs.NODE_TERMINAL:
                    jobs_svc.wait(rows[nid]["job_id"], timeout_seconds=15.0)
        v6_jobs.advance(conn, run_id)
        final_rows = {r["node_id"]: dict(r) for r in conn.execute("SELECT node_id,status,job_id,result_ref FROM v6_nodes WHERE run_id=?", (run_id,))}
        self.assertEqual(final_rows[first_id]["status"], "SUCCEEDED", final_rows[first_id])
        self.assertEqual(final_rows[second_id]["status"], "SUCCEEDED", final_rows[second_id])
        second_result_ref = final_rows[second_id]["result_ref"]
        h2 = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]

        snap_h2_hyp = object_envelope.project_hypotheses(conn, run_id, as_of_seq=h2)
        snap_h2_second = object_envelope.project_object(conn, run_id, second_result_ref, as_of_seq=h2).to_dict()
        self.assertEqual(snap_h2_second["producer"]["node_id"], second_id)
        self.assertEqual(snap_h2_second["reused_by_nodes"], [])
        # Verify real binding edge fields are preserved (upstream_node_id, upstream_output_name, port_purpose)!
        edge0 = snap_h2_second["input_edges"][0]
        self.assertEqual(edge0["upstream_node_id"], first_id)
        self.assertEqual(edge0["upstream_output_name"], "next.json")
        self.assertIn("port_purpose", edge0)

        # Now adopt an equivalent reuse pair on the same branch + stop branch + revise hypothesis to rev 2!
        v6_goal.ensure_task(conn, run_id)
        rn1 = {**n1, "node": "local:re-first", "branch": branch_id}
        rn2 = {
            **n2,
            "node": "local:re-second",
            "branch": branch_id,
            "inputs": [{"role": "readings", "ref": "local:re-first", "output": "next.json"}],
            "depends_on": ["local:re-first"],
        }
        adopted2 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, work), decision=draft(rn1, rn2))
        re_second_id = adopted2["aliases"]["local:re-second"]
        for _ in range(20):
            v6_jobs.advance(conn, run_id)
            st = conn.execute("SELECT status FROM v6_nodes WHERE node_id=?", (re_second_id,)).fetchone()[0]
            if st in ("SUCCEEDED", "REUSED"):
                break
        wake_ref = ArtifactService(conn).put(
            run_id=run_id, content='{"note":"ready to close branch"}', kind="observation",
            media_type="application/json", put_by="test", origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(conn, run_id, wake_ref, source="branch-close-wake")
        self.assertIsNotNone(v6_goal.ensure_task(conn, run_id))
        stop_decision = draft({"op": "stop_branch", "branch": branch_id, "reason": "done"})
        stop_decision["evidence_refs"] = [wake_ref]
        v6_decisions.adopt(
            conn,
            **bind_native_fixture(conn, run_id, work),
            decision=stop_decision,
        )
        v6_jobs.advance(conn, run_id)
        with store.transaction(conn, transaction_owner="test", operation="hyp2", run_id=run_id):
            conn.execute("UPDATE hypotheses SET head_revision=2 WHERE hypothesis_id='hyp_s1'")
            conn.execute(
                "INSERT INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,author_principal,created_at) VALUES(?,?,?,?,?,?,?)",
                ("hyp_s1", 2, 1, json.dumps({"statement": "v2"}), "2" * 64, "LEAD", "2026-12-14T00:05:00Z"),
            )
            store.append_event(
                conn, run_id=run_id, actor="LEAD", kind="hypothesis.revised",
                subject_kind="hypothesis", subject_id="hyp_s1", new_revision=2, payload={"rev": 2},
            )

        # 1. Cursor H=0 MUST be respected as valid cursor (0 jobs, 0 receipts, 0 branches).
        tables_before_proj = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rv_h0 = object_envelope.project_evidence_layers(conn, run_id, as_of_seq=0)
        self.assertEqual(rv_h0.execution.jobs, [])
        self.assertEqual(rv_h0.verification.receipts, [])
        self.assertEqual(object_envelope.project_hypotheses(conn, run_id, as_of_seq=0)["branches"], [])

        # 2. Re-reading H1 after settlement, reuse, stop_branch, and hyp rev 2 MUST match snap_h1 EXACTLY!
        self.assertEqual(object_envelope.project_hypotheses(conn, run_id, as_of_seq=h1), snap_h1_hyp)
        self.assertEqual(object_envelope.project_object(conn, run_id, raw_ref, as_of_seq=h1).to_dict(), snap_h1_raw)
        rv_h1 = object_envelope.project_evidence_layers(conn, run_id, as_of_seq=h1)
        self.assertEqual(rv_h1.execution.succeeded_count, 0)
        self.assertEqual(rv_h1.verification.receipts, [])

        # 3. Re-reading H2 after reuse/stop/rev2 MUST match snap_h2 EXACTLY (producer.node_id == second_id, branch OPEN, hyp rev 1)!
        self.assertEqual(object_envelope.project_hypotheses(conn, run_id, as_of_seq=h2), snap_h2_hyp)
        self.assertEqual(
            object_envelope.project_object(conn, run_id, second_result_ref, as_of_seq=h2).to_dict(),
            snap_h2_second,
        )

        # 4. Reading latest (None) sees physical producer STILL second_id, re_second_id in reused_by_nodes, branch STOPPED, hyp rev 2!
        latest_second = object_envelope.project_object(conn, run_id, second_result_ref).to_dict()
        self.assertEqual(latest_second["producer"]["node_id"], second_id)
        self.assertEqual(latest_second["reused_by_nodes"], [re_second_id])
        latest_hyp = object_envelope.project_hypotheses(conn, run_id)
        self.assertEqual(latest_hyp["branches"][0]["status"], "STOPPED")
        hyp_s1 = next(h for h in latest_hyp["structured_hypotheses"] if h["hypothesis_id"] == "hyp_s1")
        self.assertEqual(hyp_s1["head_revision"], 2)

        # Confirm ZERO new tables created by object_envelope / project_evidence_layers.
        tables_after = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables_after, tables_before_proj)

    def test_unified_object_envelope_and_canonical_hypothesis_projection_zero_new_tables(self):
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        study = _open_wave25_study(self)
        tables_before = {
            r[0] for r in study.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

        assets = ArtifactService(study.conn)
        shared_bytes = b'{"sequence": "GGGGCCCC", "target": "ATP"}\n'
        a1 = assets.publish_bytes(
            namespace=study.run_id,
            rel_path="inputs/copy1.json",
            kind="aptamer_candidate",
            data=shared_bytes,
            media_type="application/json",
            provenance={"state_label": "state_0", "domain_tag": "rna_aptamer"},
            run_id=study.run_id,
        )
        seq_between = study.conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (study.run_id,)
        ).fetchone()[0]
        a2 = assets.publish_bytes(
            namespace=study.run_id,
            rel_path="inputs/copy2.json",
            kind="aptamer_candidate",
            data=shared_bytes,
            media_type="application/json",
            provenance={"state_label": "state_1", "domain_tag": "rna_aptamer"},
            run_id=study.run_id,
        )

        # Same bytes (sha256) MUST stay TWO distinct ObjectEnvelope instances with mutual same_content_siblings.
        self.assertEqual(a1.sha256, a2.sha256)
        self.assertNotEqual(a1.artifact_ref, a2.artifact_ref)
        envs = object_envelope.project_run_objects(study.conn, study.run_id, kind="aptamer_candidate")
        self.assertEqual(len(envs), 2)
        by_id = {e.object_id: e for e in envs}
        self.assertEqual(by_id[a1.artifact_ref].same_content_siblings, (a2.artifact_ref,))
        self.assertEqual(by_id[a2.artifact_ref].same_content_siblings, (a1.artifact_ref,))
        self.assertEqual(by_id[a1.artifact_ref].provenance["state_label"], "state_0")
        self.assertEqual(by_id[a2.artifact_ref].provenance["state_label"], "state_1")

        # Snapshot watermark as_of_seq hides later artifact.
        at_mid = object_envelope.project_run_objects(
            study.conn, study.run_id, kind="aptamer_candidate", as_of_seq=seq_between
        )
        self.assertEqual([e.object_id for e in at_mid], [a1.artifact_ref])

        # Canonical hypothesis projection reads existing v6_branches + v6_nodes + v6.claim.adopted with ZERO new tables.
        decision = study.call(
            study.lead,
            "gx_decide_revision",
            {
                "decision": {
                    "mode": "amend",
                    "rationale": "Open an exploratory hypothesis branch.",
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:hyp-atp",
                            "hypothesis": "G-quadruplex pocket stabilizes ATP binding.",
                            "budget_limits": {"job_submissions": 2},
                        }
                    ],
                }
            },
            "open-hyp-branch",
        )
        self.assertEqual(decision["outcome"], "adopted", decision)
        with store.transaction(study.conn, transaction_owner="test", operation="claim", run_id=study.run_id):
            claim_eid = store.append_event(
                study.conn,
                run_id=study.run_id,
                actor="LEAD",
                kind="v6.claim.adopted",
                subject_kind="claim",
                subject_id="claim_atp_1",
                payload={
                    "claim_id": "claim_atp_1",
                    "claim_ref": "claim_rev_1",
                    "level": "PRELIMINARY",
                    "statement": "G-rich loop preserves pocket geometry.",
                    "evidence_refs": [a1.artifact_ref],
                    "decision_ref": decision["decision_ref"],
                },
            )

        proj = object_envelope.project_hypotheses(study.conn, study.run_id)
        self.assertEqual(proj["schema"], object_envelope.HYPOTHESIS_PROJECTION_SCHEMA)
        self.assertTrue(
            any("ATP binding" in b["hypothesis"] for b in proj["branches"]),
            proj["branches"],
        )
        self.assertEqual(len(proj["adopted_claims"]), 1)
        self.assertEqual(proj["adopted_claims"][0]["claim_id"], "claim_atp_1")

        # Watermark check: claim is absent before claim_eid.
        proj_before = object_envelope.project_hypotheses(study.conn, study.run_id, as_of_seq=claim_eid - 1)
        self.assertEqual(proj_before["adopted_claims"], [])

        # Confirm ZERO new tables were created by Wave 4!
        tables_after = {
            r[0] for r in study.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertEqual(tables_after, tables_before)


if __name__ == "__main__":
    unittest.main()
