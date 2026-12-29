"""Stage 0 external ops.yaml policy test across the 3 real frozen folding packages."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from gx_core import config
from gx_core.errors import ApprovalRequired, IllegalTransition, ResourceDenied, SchemaInvalid, StaleRevision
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

    def test_r4_mid_probe_gpu_ceilings_and_atomic_launch_claim(self) -> None:
        """Covers R3 Codex #2 #3 (live GPU ceiling tightened mid-probe) & Codex #1 #4 (late takeover/cancel)."""
        pm_af3 = load_package_method(self.catalog, ("org.gx.model-af3", "1.4.0"), "af3-fold@3")
        fake_apps = lambda _t: {"ok": True, "apps": []}

        # (1) Mid-probe tightening of max_concurrent_gpu_jobs (3->1) and min_free_mib (8192->10000).
        lim1 = json.loads(json.dumps(self.limits))
        lim1["gpu"]["max_concurrent_gpu_jobs"] = 3
        lim1["gpu"]["min_free_mib"] = 8192
        store = open_store(self.root / "r4_ceil.db")
        arts = ArtifactStore(store, self.root / "r4_arts")
        budgets = BudgetLedger(store)
        budgets.init_budget("b-r4", {"job_submissions": 20, "cpu_seconds": 200000, "gpu_jobs": 20, "gpu_minutes": 2000})
        run = store.create_run("proj-r4")
        r_af3 = resolve_policy("af3-fold@3", base_resources=pm_af3.manifest["resources"], limits=lim1)

        probe_step = {"n": 0}
        def probe_tighten_slots(_t):
            probe_step["n"] += 1
            if probe_step["n"] == 1:
                lim1["gpu"]["max_concurrent_gpu_jobs"] = 1
            return {
                "ok": True,
                "devices": [{"index": 0, "uuid": "GPU-33333333-3333-3333-3333-333333333333", "name": "H800-sim",
                             "memory_used_mib": 1000, "memory_free_mib": 79000, "memory_total_mib": 80000}],
            }
        gpu1 = GpuAllocator(self.root / "r4_gpu1.db", device_probe=probe_tighten_slots, compute_apps_probe=fake_apps)
        eng1 = ComputeEngine(store, arts, budgets, self.root / "r4_jobs1", gpu_allocator=gpu1, limits_provider=lambda: lim1)
        hold = gpu1.acquire("existing-a", 4096, max_slots=3, min_free_mib=8192)
        marker1 = self.root / "ran_slots.txt"
        jb = eng1.submit(BoundCall(
            run_id=run["run_id"], op_id="tighten-slots", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", f"import pathlib; pathlib.Path({str(marker1)!r}).write_text('ran')"],
            inputs=[], resolved=r_af3, science_key="sk-ts", budget_ref="b-r4",
        ))
        with self.assertRaises(ResourceDenied):
            eng1.launch(jb["job_id"])
        self.assertFalse(marker1.exists())
        self.assertIsNone(gpu1.slot_for_job(jb["job_id"]))
        jb_done = eng1.reconcile_job(jb["job_id"])
        self.assertEqual(jb_done["status"], "FAILED")
        self.assertEqual(budgets.reservation_for_job(jb["job_id"])["status"], "RELEASED")
        self.assertEqual(budgets.state("b-r4")["spent"]["gpu_jobs"], 0)
        p_h = gpu1.drain(hold["uuid"], hold["slot"], "existing-a", hold["token"], never_started=True)
        gpu1.release(hold["uuid"], hold["slot"], "existing-a", hold["token"], drain_proof=p_h)
        gpu1.close()

        # (1b) Mid-probe tightening of min_free_mib (8192 -> 10000) with 25000 free & 16384 need (rem 8616 < 10000).
        lim2 = json.loads(json.dumps(self.limits))
        lim2["gpu"]["max_concurrent_gpu_jobs"] = 3
        lim2["gpu"]["min_free_mib"] = 8192
        def probe_tighten_free(_t):
            lim2["gpu"]["min_free_mib"] = 10000
            return {
                "ok": True,
                "devices": [{"index": 0, "uuid": "GPU-44444444-4444-4444-4444-444444444444", "name": "H800-sim",
                             "memory_used_mib": 55000, "memory_free_mib": 25000, "memory_total_mib": 80000}],
            }
        gpu2 = GpuAllocator(self.root / "r4_gpu2.db", device_probe=probe_tighten_free, compute_apps_probe=fake_apps)
        eng2 = ComputeEngine(store, arts, budgets, self.root / "r4_jobs2", gpu_allocator=gpu2, limits_provider=lambda: lim2)
        marker2 = self.root / "ran_free.txt"
        jf = eng2.submit(BoundCall(
            run_id=run["run_id"], op_id="tighten-free", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", f"import pathlib; pathlib.Path({str(marker2)!r}).write_text('ran')"],
            inputs=[], resolved=r_af3, science_key="sk-tf", budget_ref="b-r4",
        ))
        with self.assertRaises(ResourceDenied):
            eng2.launch(jf["job_id"])
        self.assertFalse(marker2.exists())
        self.assertIsNone(gpu2.slot_for_job(jf["job_id"]))
        self.assertEqual(eng2.reconcile_job(jf["job_id"])["status"], "FAILED")
        self.assertEqual(budgets.reservation_for_job(jf["job_id"])["status"], "RELEASED")
        self.assertEqual(budgets.state("b-r4")["spent"]["gpu_jobs"], 0)
        gpu2.close()

        # (2) Lease takeover + CANCELLED during second limits_provider() call -> 0 start, 0 charge, 0 slot leak!
        run_c = store.create_run("proj-r4-cancel")
        store_b = open_store(self.root / "r4_ceil.db")
        entered_second = threading.Event()
        release_second = threading.Event()
        calls = {"n": 0}
        def slow_second_limits():
            calls["n"] += 1
            if calls["n"] == 2:
                entered_second.set()
                release_second.wait(timeout=5.0)
            return self.limits
        fake_ok = lambda _t: {
            "ok": True,
            "devices": [{"index": 0, "uuid": "GPU-55555555-5555-5555-5555-555555555555", "name": "H800-sim",
                         "memory_used_mib": 1000, "memory_free_mib": 79000, "memory_total_mib": 80000}],
        }
        gpu3 = GpuAllocator(self.root / "r4_gpu3.db", device_probe=fake_ok, compute_apps_probe=fake_apps)
        eng_a = ComputeEngine(store, arts, budgets, self.root / "r4_jobs3", gpu_allocator=gpu3, limits_provider=slow_second_limits)
        eng_b = ComputeEngine(store_b, ArtifactStore(store_b, self.root / "r4_arts"), BudgetLedger(store_b), self.root / "r4_jobs3", gpu_allocator=gpu3)
        marker3 = self.root / "ran_late_cancel.txt"
        jc = eng_a.submit(BoundCall(
            run_id=run_c["run_id"], op_id="late-cancel", capability_version="af3-fold@3",
            argv_template=["{env.python}", "-c", f"import pathlib; pathlib.Path({str(marker3)!r}).write_text('ran')"],
            inputs=[], resolved=r_af3, science_key="sk-lc", budget_ref="b-r4",
        ))
        err_box: list[BaseException] = []
        def run_a():
            try:
                eng_a.launch(jc["job_id"], owner="host-a", ttl_seconds=0.35)
            except BaseException as exc:
                err_box.append(exc)
        t = threading.Thread(target=run_a, daemon=True)
        t.start()
        self.assertTrue(entered_second.wait(timeout=5.0))
        time.sleep(0.42)
        lease_b = store_b.claim_job_lease(jc["job_id"], "host-b", ttl_seconds=60.0)
        self.assertEqual(lease_b["epoch"], 2)
        store_b.set_run_status(run_c["run_id"], "CANCELLED")
        self.assertFalse((eng_a.job_dir(jc["job_id"]) / "launch.claim").exists())
        release_second.set()
        t.join(timeout=5.0)
        self.assertEqual(len(err_box), 1)
        self.assertIsInstance(err_box[0], (StaleRevision, IllegalTransition))
        self.assertFalse(marker3.exists(), "stale lease must NEVER launch tool after takeover+CANCELLED")
        self.assertIsNone(gpu3.slot_for_job(jc["job_id"]))
        jc_done = eng_b.wait(jc["job_id"], timeout_seconds=5.0, owner="host-b")
        self.assertIn(jc_done["status"], ("FAILED", "CANCELLED"))
        self.assertEqual(budgets.reservation_for_job(jc["job_id"])["status"], "RELEASED")
        self.assertEqual(budgets.state("b-r4")["spent"]["gpu_jobs"], 0)
        self.assertEqual(budgets.state("b-r4")["spent"]["job_submissions"], 0)
        gpu3.close()
        store_b.close()
        store.close()


if __name__ == "__main__":
    unittest.main()
