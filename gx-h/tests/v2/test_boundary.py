"""Stage 0 boundary audit: AST transitive imports, clean-subprocess sys.modules, and LOC cap."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[2]
V2_DIR = HARNESS_ROOT / "gx_core" / "v2"
FORBIDDEN_PREFIXES = (
    "gx_core.p0",
    "gx_core.jobs.verification",
    "gx_core.jobs.service",
    "gx_core.jobs.runner",
    "gx_core.jobs.capacity",
    "gx_core.artifacts.service",
)
BIO_TOKENS = ("gemmi", "biopython", "rdkit", "mdanalysis", "anndata", "gx_bio", "openmm", "torch", "jax")
MAX_STAGE0_LOC = 3500


def _resolve_import(module_name: str, is_pkg_init: bool, node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.level:
            parts = module_name.split(".")
            drop = node.level - 1 if is_pkg_init else node.level
            base = ".".join(parts[:-drop] if drop > 0 else parts)
            if node.module:
                target = f"{base}.{node.module}" if base else node.module
                return [target] + [f"{target}.{a.name}" for a in node.names if a.name != "*"]
            return [f"{base}.{alias.name}" if base else alias.name for alias in node.names]
        if node.module:
            return [node.module] + [f"{node.module}.{a.name}" for a in node.names if a.name != "*"]
    return []


def _module_file(fullname: str) -> tuple[Path | None, bool]:
    rel = Path(*fullname.split("."))
    py = HARNESS_ROOT / f"{rel}.py"
    if py.is_file():
        return py, False
    init = HARNESS_ROOT / rel / "__init__.py"
    if init.is_file():
        return init, True
    return None, False


class TestStage0Boundary(unittest.TestCase):
    def test_empty_init_and_loc_budget(self) -> None:
        init_text = (V2_DIR / "__init__.py").read_text(encoding="utf-8")
        self.assertEqual(init_text, "", "gx_core/v2/__init__.py must stay empty")
        total_loc = sum(
            len(p.read_text(encoding="utf-8").splitlines())
            for p in V2_DIR.iterdir()
            if p.is_file() and p.suffix in (".py", ".sql")
        )
        self.assertLessEqual(total_loc, MAX_STAGE0_LOC, f"Stage 0 LOC {total_loc} exceeds hard cap {MAX_STAGE0_LOC}")

    def test_ast_transitive_imports_zero_p0_and_bio(self) -> None:
        visited: set[str] = set()
        queue: list[str] = [
            f"gx_core.v2.{p.stem}" for p in sorted(V2_DIR.glob("*.py")) if p.name != "__init__.py"
        ]
        violations: list[str] = []
        while queue:
            mod = queue.pop(0)
            if mod in visited:
                continue
            visited.add(mod)
            path, is_init = _module_file(mod)
            if path is None:
                continue
            parts = mod.split(".")
            for i in range(1, len(parts)):
                parent = ".".join(parts[:i])
                if parent.startswith("gx_core") and parent not in visited:
                    queue.append(parent)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            # For parent package __init__.py only top-level imports execute on submodule import;
            # for regular modules inspect ALL nodes including function-level dynamic imports.
            nodes = tree.body if is_init else list(ast.walk(tree))
            for node in nodes:
                for target in _resolve_import(mod, is_init, node):
                    if any(target == p or target.startswith(p + ".") for p in FORBIDDEN_PREFIXES):
                        violations.append(f"{mod} -> {target}")
                    low = target.lower()
                    if any(tok == low or low.startswith(tok + ".") or f".{tok}" in low for tok in BIO_TOKENS):
                        violations.append(f"bio:{mod} -> {target}")
                    if target.startswith("gx_core") and target not in visited:
                        queue.append(target)
        self.assertEqual(violations, [], f"Forbidden transitive imports detected: {violations}")

    def test_clean_subprocess_lifecycle_sys_modules_and_tables(self) -> None:
        script = r"""
import json, sys, tempfile
from pathlib import Path
from gx_core.v2.store import open_store
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.ops_policy import resolve_policy, compute_science_key
from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v2.verifier import VerifierRegistry
from gx_core.v2.compute import BoundCall, ComputeEngine

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    store = open_store(root / "proj.db")
    arts = ArtifactStore(store, root / "arts")
    budgets = BudgetLedger(store)
    gpu_alloc = GpuAllocator(root / "gpu.db")
    engine = ComputeEngine(store, arts, budgets, root / "jobs", gpu_allocator=gpu_alloc, verifier_registry=VerifierRegistry())

    run = store.create_run("proj-boundary")
    budgets.init_budget("b1", {"job_submissions": 10, "cpu_seconds": 1000})
    in_ref = arts.seal(run["run_id"], b"hello-v2", media_type="application/octet-stream", object_type="custom.raw/1")
    res = resolve_policy("echo@1", base_resources={"cpu_threads": 1, "wall_seconds": 10, "memory_mib": 128})
    skey = compute_science_key("echo@1", code_closure="inline", inputs=[{"role": "inp", "seq": 0, "sha256": in_ref.sha256}])
    call = BoundCall(
        run_id=run["run_id"], op_id="op1", capability_version="echo@1",
        argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[2], 'out.txt').write_bytes(pathlib.Path(sys.argv[1]).read_bytes())", "{in.inp}", "{out.dir}"],
        inputs=[NamedInputEdge("inp", in_ref.ref, seq=0)],
        resolved=res, science_key=skey, budget_ref="b1",
    )
    job = engine.submit(call)
    engine.launch(job["job_id"])
    done = engine.wait(job["job_id"], timeout_seconds=15.0)
    seal = store.seal_idempotent(run["run_id"], "seal1", {"x": 1}, actor="host", kind="milestone.sealed", payload={"ok": True}, outbox_key="seal:1")
    proj_tables = sorted(r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    node_tables = sorted(r[0] for r in gpu_alloc.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    p0_mods = sorted(k for k in sys.modules if k.startswith(("gx_core.p0", "gx_core.jobs.verification", "gx_core.jobs.runner", "gx_core.jobs.capacity")))
    bio_mods = sorted(k for k in sys.modules if k == "Bio" or k.startswith("Bio.") or any(t in k.lower() for t in ("gemmi", "biopython", "rdkit", "anndata", "mdanalysis", "gx_bio")))
    print(json.dumps({"status": done["status"], "sealed": seal["sealed"], "proj_tables": proj_tables, "node_tables": node_tables, "p0_mods": p0_mods, "bio_mods": bio_mods}))
    gpu_alloc.close()
    store.close()
"""
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{HARNESS_ROOT.parent}:{HARNESS_ROOT}"}
        done = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(done.returncode, 0, f"subprocess failed:\nSTDOUT: {done.stdout}\nSTDERR: {done.stderr}")
        payload = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "SUCCEEDED")
        self.assertTrue(payload["sealed"])
        self.assertEqual(payload["p0_mods"], [])
        self.assertEqual(payload["bio_mods"], [])
        self.assertEqual(payload["node_tables"], ["gpu_slots"])
        self.assertEqual(
            payload["proj_tables"],
            [
                "artifacts", "budget_reservations", "budgets", "coordinator_leases", "events",
                "idempotency", "job_leases", "jobs", "outbox", "runs", "schema_meta",
            ],
        )


if __name__ == "__main__":
    unittest.main()
