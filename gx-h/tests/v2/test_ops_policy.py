"""Stage 0 external ops.yaml policy test across the 3 real frozen folding packages."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from gx_core import config
from gx_core.errors import ApprovalRequired, IllegalTransition, ResourceDenied, SchemaInvalid
from gx_core.plugins.catalog import Catalog
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, ComputeEngine
from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v2.ops_policy import compute_science_key, load_package_method, resolve_policy
from gx_core.v2.store import open_store

THREE_FOLD_PACKAGES = (
    (("org.gx.model-colabfold", "1.3.0"), "colabfold-af2-fold@4", "d35ef00b59a9", 4800, 10800),
    (("org.gx.model-protenix", "1.5.0"), "protenix-v2-fold@2", "84453f9ffb52", 4800, 10800),
    (("org.gx.model-af3", "1.4.0"), "af3-fold@3", "0ed1d4f219e9", 2400, 5400),
)

OPS_YAML_2700 = """
schema: gx.ops/1
site:
  - match: {capabilities: [colabfold-af2-fold@4, protenix-v2-fold@2, af3-fold@3]}
    set: {wall_seconds: 2700}
"""


class TestStage0OpsPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalog = Catalog.current()
        self.limits = config.limits()
        self.limits["cpu"]["max_pool_workers"] = 8

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_three_frozen_packages_ops_yaml_1200_to_2700_and_replay(self) -> None:
        ops_path = self.root / "ops.yaml"
        ops_path.write_text(OPS_YAML_2700, encoding="utf-8")

        # Snapshot original package SHAs and catalog files before dispatch.
        cfg_files = [
            config.CONFIG_DIR / "workflow_packages.json",
            config.CONFIG_DIR / "version_routing.json",
            config.CONFIG_DIR / "static_catalog_index.json",
        ]
        before_cfg = {p: p.read_bytes() for p in cfg_files}

        fake_dev = lambda _t: {
            "ok": True,
            "devices": [{"index": 0, "uuid": "GPU-11111111-1111-1111-1111-111111111111", "name": "H800-sim",
                         "memory_used_mib": 1000, "memory_free_mib": 79000, "memory_total_mib": 80000}],
        }
        fake_apps = lambda _t: {"ok": True, "apps": []}

        store = open_store(self.root / "ops.db")
        arts = ArtifactStore(store, self.root / "arts")
        budgets = BudgetLedger(store)
        gpu_alloc = GpuAllocator(self.root / "gpu.db", device_probe=fake_dev, compute_apps_probe=fake_apps)
        engine = ComputeEngine(store, arts, budgets, self.root / "jobs", gpu_allocator=gpu_alloc)
        run = store.create_run("proj-ops")
        budgets.init_budget("b-ops", {"job_submissions": 50, "cpu_seconds": 500000, "gpu_jobs": 50, "gpu_minutes": 5000})
        inp_ref = arts.seal(run["run_id"], b">seq\nACDEFGHIK\n", object_type="bio.sequence/1")
        inp_list = [{"role": "request", "seq": 0, "sha256": inp_ref.sha256}]

        ops_changed = 0
        skey_drifted = 0
        seed_mutated = 0
        timeout_changed = 0

        for pkg_key, cap_ver, sha_prefix, exp_cpu_1200, exp_cpu_2700 in THREE_FOLD_PACKAGES:
            pm = load_package_method(self.catalog, pkg_key, cap_ver)
            self.assertTrue(pm.package.pin.digest.startswith(sha_prefix), f"{cap_ver}: {pm.package.pin.digest}")

            r1200 = resolve_policy(
                cap_ver, base_resources=pm.manifest["resources"], limits=self.limits,
                package_id=pm.package.pin.id, package_version=pm.package.pin.version, package_sha=pm.package.pin.digest,
            )
            r2700 = resolve_policy(
                cap_ver, base_resources=pm.manifest["resources"], ops_config=ops_path, limits=self.limits,
                package_id=pm.package.pin.id, package_version=pm.package.pin.version, package_sha=pm.package.pin.digest,
                source_version="ops.yaml@v1",
            )
            self.assertEqual(r1200.wall_seconds, 1200)
            self.assertEqual(r2700.wall_seconds, 2700)
            self.assertEqual(r1200.budget_amounts["gpu_minutes"], 20)
            self.assertEqual(r2700.budget_amounts["gpu_minutes"], 45)
            self.assertEqual(r1200.budget_amounts["cpu_seconds"], exp_cpu_1200)
            self.assertEqual(r2700.budget_amounts["cpu_seconds"], exp_cpu_2700)

            skey_1200 = compute_science_key(cap_ver, code_closure=pm.package.pin.digest, inputs=inp_list, params={"recycles": 3}, effective_seeds=[42])
            skey_2700 = compute_science_key(cap_ver, code_closure=pm.package.pin.digest, inputs=inp_list, params={"recycles": 3}, effective_seeds=[42])
            skey_seed99 = compute_science_key(cap_ver, code_closure=pm.package.pin.digest, inputs=inp_list, params={"recycles": 3}, effective_seeds=[99])
            if skey_1200 != skey_2700:
                skey_drifted += 1
            if skey_1200 != skey_seed99:
                seed_mutated += 1
            if r1200.ops_sha != r2700.ops_sha:
                ops_changed += 1

            # Dispatch isolated attempt 1 at 1200s and retry attempt 2 at 2700s -> check spec.json timeout_seconds.
            stub_argv = ["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'done.json').write_text('{\"ok\":true}')", "{out.dir}"]
            call1 = BoundCall(
                run_id=run["run_id"], op_id=f"op:{cap_ver}", capability_version=cap_ver,
                argv_template=stub_argv, inputs=[NamedInputEdge("request", inp_ref.ref, seq=0)],
                resolved=r1200, science_key=skey_1200, budget_ref="b-ops", effective_seeds=[42],
            )
            j1 = engine.submit(call1, attempt_id=1)
            engine.launch(j1["job_id"])
            j1_done = engine.wait(j1["job_id"], timeout_seconds=15.0)
            self.assertEqual(j1_done["status"], "SUCCEEDED")
            spec1 = json.loads((engine.job_dir(j1["job_id"]) / "spec.json").read_text(encoding="utf-8"))

            call2 = BoundCall(
                run_id=run["run_id"], op_id=f"op:{cap_ver}", capability_version=cap_ver,
                argv_template=stub_argv, inputs=[NamedInputEdge("request", inp_ref.ref, seq=0)],
                resolved=r2700, science_key=skey_2700, budget_ref="b-ops", effective_seeds=[42],
            )
            j2 = engine.submit(call2, attempt_id=2)
            engine.launch(j2["job_id"])
            j2_done = engine.wait(j2["job_id"], timeout_seconds=15.0)
            self.assertEqual(j2_done["status"], "SUCCEEDED")
            spec2 = json.loads((engine.job_dir(j2["job_id"]) / "spec.json").read_text(encoding="utf-8"))

            self.assertEqual(spec1["timeout_seconds"], 1200)
            self.assertEqual(spec2["timeout_seconds"], 2700)
            if spec1["timeout_seconds"] != spec2["timeout_seconds"]:
                timeout_changed += 1

            # Re-verify original package digest is completely untouched.
            self.assertEqual(self.catalog.verified(pkg_key).pin.digest, pm.package.pin.digest)
            # Re-reading old attempt 1 from DB still preserves 1200s while attempt 2 preserves 2700s.
            self.assertEqual(engine.get_job(j1["job_id"])["resources"]["wall_seconds"], 1200)
            self.assertEqual(engine.get_job(j2["job_id"])["resources"]["wall_seconds"], 2700)

        self.assertEqual(skey_drifted, 0)
        self.assertEqual(ops_changed, 3)
        self.assertEqual(timeout_changed, 3)
        self.assertEqual(seed_mutated, 3)
        for p, orig in before_cfg.items():
            self.assertEqual(p.read_bytes(), orig, f"catalog/index file modified: {p}")

        # Ceiling enforcement: 2701s > gpu.max_wall_minutes (45*60=2700) must be refused!
        pm_af3 = load_package_method(self.catalog, ("org.gx.model-af3", "1.4.0"), "af3-fold@3")
        with self.assertRaises(ResourceDenied):
            resolve_policy(
                "af3-fold@3",
                base_resources=pm_af3.manifest["resources"],
                ops_config={"match": {"capabilities": ["af3-fold@3"]}, "set": {"wall_seconds": 2701}},
                limits=self.limits,
            )
        # Non-ops fields (e.g. gpu), unknown match keys, and null wall_seconds refused!
        with self.assertRaises(SchemaInvalid):
            resolve_policy(
                "af3-fold@3",
                base_resources=pm_af3.manifest["resources"],
                ops_config={"match": {"capabilities": ["af3-fold@3"]}, "set": {"gpu": None}},
                limits=self.limits,
            )
        with self.assertRaises(SchemaInvalid):
            resolve_policy(
                "af3-fold@3",
                base_resources=pm_af3.manifest["resources"],
                ops_config={"match": {"capabilitie": ["af3-fold@3"]}, "set": {"wall_seconds": 2700}},
                limits=self.limits,
            )
        with self.assertRaises(SchemaInvalid):
            resolve_policy(
                "af3-fold@3",
                base_resources=pm_af3.manifest["resources"],
                ops_config={"match": {"capabilities": ["af3-fold@3"]}, "set": {"wall_seconds": None}},
                limits=self.limits,
            )

        # Live launch re-checks: disabling gpu_jobs, lowering wall ceiling, pausing/cancelling run,
        # or expected_gpu UUID mismatch MUST block launch with ZERO start!
        live_lim = json.loads(json.dumps(self.limits))
        eng_live = ComputeEngine(store, arts, budgets, self.root / "jobs_live", gpu_allocator=gpu_alloc, limits_provider=lambda: live_lim)
        r_af3_2700 = resolve_policy(
            "af3-fold@3", base_resources=pm_af3.manifest["resources"], ops_config=ops_path, limits=live_lim,
            expected_gpu={"uuid": "GPU-22222222-2222-2222-2222-222222222222", "name": "H800-B", "total_mib": 80000},
        )
        j_live = eng_live.submit(BoundCall(
            run_id=run["run_id"], op_id="live_recheck", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", "pass"], inputs=[], resolved=r_af3_2700, science_key="sk-live", budget_ref="b-ops",
        ))
        # (a) GPU switch turned off after admit -> refused!
        live_lim["switches"]["gpu_jobs"]["value"] = False
        with self.assertRaises(ApprovalRequired):
            eng_live.launch(j_live["job_id"])
        live_lim["switches"]["gpu_jobs"]["value"] = True
        # (b) max_wall_minutes lowered to 44 after admit -> refused!
        live_lim["gpu"]["max_wall_minutes"] = 44
        with self.assertRaises(ResourceDenied):
            eng_live.launch(j_live["job_id"])
        live_lim["gpu"]["max_wall_minutes"] = 45
        # (c) Run paused/cancelled after admit -> refused!
        store.set_run_status(run["run_id"], "PAUSED")
        with self.assertRaises(IllegalTransition):
            eng_live.launch(j_live["job_id"])
        store.set_run_status(run["run_id"], "ACTIVE")
        # (d) Frozen expected_gpu UUID B when probe only sees UUID 1111... -> refused!
        with self.assertRaises(ResourceDenied):
            eng_live.launch(j_live["job_id"])

        # (e) Live max_concurrent_gpu_jobs lowered 3->1 and min_free_mib raised 8192->10000 enforced at launch!
        live_lim["gpu"]["max_concurrent_gpu_jobs"] = 1
        r_plain = resolve_policy("af3-fold@3", base_resources=pm_af3.manifest["resources"], ops_config=ops_path, limits=live_lim)
        hold_slot = gpu_alloc.acquire("existing-gpu-job", 4096, max_slots=3, min_free_mib=8192)
        j_cap = eng_live.submit(BoundCall(
            run_id=run["run_id"], op_id="live_slot_cap", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", "pass"], inputs=[], resolved=r_plain, science_key="sk-cap", budget_ref="b-ops",
        ))
        with self.assertRaises(ResourceDenied):
            eng_live.launch(j_cap["job_id"])
        p_hold = gpu_alloc.drain(hold_slot["uuid"], hold_slot["slot"], "existing-gpu-job", hold_slot["token"], never_started=True)
        gpu_alloc.release(hold_slot["uuid"], hold_slot["slot"], "existing-gpu-job", hold_slot["token"], drain_proof=p_hold)

        # (f) Cancelling run during device_probe aborts before detach and releases GPU slot cleanly!
        cancel_triggered = {"done": False}
        def cancel_during_probe(_t):
            if not cancel_triggered["done"]:
                cancel_triggered["done"] = True
                store.set_run_status(run["run_id"], "CANCELLED")
            return fake_dev(_t)
        gpu_c = GpuAllocator(self.root / "gpu_cancel_probe.db", device_probe=cancel_during_probe, compute_apps_probe=fake_apps)
        eng_c = ComputeEngine(store, arts, budgets, self.root / "jobs_cprobe", gpu_allocator=gpu_c, limits_provider=lambda: live_lim)
        j_cp = eng_c.submit(BoundCall(
            run_id=run["run_id"], op_id="cancel_in_probe", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", "pass"], inputs=[], resolved=r_plain, science_key="sk-cp", budget_ref="b-ops",
        ))
        with self.assertRaises(IllegalTransition):
            eng_c.launch(j_cp["job_id"])
        self.assertIsNone(gpu_c.slot_for_job(j_cp["job_id"]), "aborted launch must not leak GPU slot")
        self.assertEqual(gpu_c.list_slots(), [])
        gpu_c.close()

        # (g) capabilities: null and match: null rejected cleanly with SchemaInvalid!
        with self.assertRaises(SchemaInvalid):
            resolve_policy("af3-fold@3", base_resources=pm_af3.manifest["resources"], ops_config={"match": {"capabilities": None}, "set": {"wall_seconds": 2700}}, limits=self.limits)
        with self.assertRaises(SchemaInvalid):
            resolve_policy("af3-fold@3", base_resources=pm_af3.manifest["resources"], ops_config={"schema": "gx.ops/1", "site": [{"match": None, "set": {"wall_seconds": 2700}}]}, limits=self.limits)
        gpu_alloc.close()
        store.close()


if __name__ == "__main__":
    unittest.main()
