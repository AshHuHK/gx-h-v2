"""GX v3.9 (A + B Combined) acceptance tests: anti-ratchet CI gate, item-level R15 cache (2B), esm2_3b unlock & long AF_UNIX socket."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import tokenize
import types
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))
_BIO_DIR = _GX_H / "gx_libs" / "methods" / "bio"
if str(_BIO_DIR) not in sys.path:
    sys.path.insert(0, str(_BIO_DIR))

from gx_core.v3.cli import _ingest_data_files, open_v3_workspace
from gx_core.v3.evidence import fold_with_provenance
from gx_core.v3.session import resident_tool_schemas
from gx_libs.services.hot_weights import HotWeightsClient, HotWeightsServer, normalize_socket_path


class TestV39ABSlimmingAndItemCache(unittest.TestCase):
    def test_01_anti_ratchet_ci_gates_and_explicit_retirements(self) -> None:
        # 1. Hard combined core LOC ceiling: gx_core/v2 + gx_core/v3 <= 11,800 LOC
        total_loc = 0
        semis: list[str] = []
        for sub in ("v2", "v3"):
            for p in sorted((_GX_H / "gx_core" / sub).glob("*.py")):
                total_loc += len(p.read_text(encoding="utf-8").splitlines())
                with p.open("rb") as fh:
                    semis.extend(
                        f"{sub}/{p.name}:{tok.start[0]}"
                        for tok in tokenize.tokenize(fh.readline)
                        if tok.type == tokenize.OP and tok.string == ";"
                    )
        # Honest anti-ratchet gate: byte budget + zero 1-line golfing (replaces LOC-only ceiling that incentivized horizontal compression!)
        v3_bytes = sum(p.stat().st_size for p in (_GX_H / "gx_core" / "v3").glob("*.py"))
        self.assertLessEqual(v3_bytes, 570_000, f"Core v3 byte budget violated: {v3_bytes} > 570000")
        self.assertEqual(semis, [], f"Semicolons found in core: {semis}")

        # 2. Tool schema red lines
        lead = resident_tool_schemas(blind=False)
        blind = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead), 7)
        self.assertEqual(len(blind), 3)
        lead_bytes = len(json.dumps(lead, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(lead_bytes, 4200, f"LEAD_TOOLS exceeded 4200 B: {lead_bytes}")

        # 3. Zero-trigger B1 & peripheral lit_evidence files are physically gone
        self.assertFalse((_GX_H / "gx_core" / "v3" / "memory.py").exists())
        self.assertFalse((_GX_H / "gx_libs" / "methods" / "general" / "lit_evidence.py").exists())

        # 4. Retired B2/B3/B5 symbols are absent from core modules
        import gx_core.v3.catalog as v3_cat
        import gx_core.v3.evidence as v3_ev
        import gx_core.v3.session as v3_sess
        self.assertFalse(hasattr(v3_cat, "load_installed_method_spec"))
        self.assertFalse(hasattr(v3_cat, "discover_plain_plugins"))
        self.assertFalse(hasattr(v3_ev, "fold_board_delta"))
        self.assertFalse(hasattr(v3_ev, "run_post_filter"))
        self.assertFalse(hasattr(v3_sess, "_WORK_EXEC_WRAPPER"))

        # 5. Real-workspace performance CI gate: 500 files / 120 MiB + 64 MiB out/ -> gx_exec("true") < 150 ms & 0 copies!
        import time as _time
        with tempfile.TemporaryDirectory(prefix="gx_v39_perf_") as td:
            root = Path(td)
            s_perf, _r_perf = open_v3_workspace(root / "ws_perf", gpu_slots_db=root / "gpu.db")
            try:
                chunk = b"X" * (240 * 1024)
                for idx_f in range(500):
                    (s_perf.work_dir / f"f{idx_f:03d}.dat").write_bytes(chunk)
                big_out = s_perf.work_dir / "out" / "existing_64m.bin"
                big_out.write_bytes(b"Y" * (64 * 1024 * 1024))
                st_before = big_out.stat()
                times_ms = []
                for _ in range(3):
                    t0 = _time.perf_counter()
                    r_t = s_perf.gx_exec("true")
                    times_ms.append((_time.perf_counter() - t0) * 1000.0)
                    self.assertEqual(r_t["returncode"], 0)
                    self.assertEqual(r_t["sealed_outputs"], [])
                self.assertLess(min(times_ms), 150.0, f"gx_exec('true') regressed in 500-file/120MiB workspace: {times_ms}")
                self.assertEqual(big_out.stat().st_ino, st_before.st_ino)
                self.assertEqual(big_out.stat().st_mtime_ns, st_before.st_mtime_ns)
            finally:
                s_perf.close(); s_perf.store.close()

        # 6. catalog.py header sniff must read <= 64 bytes (never full read_bytes() on huge blobs!)
        with tempfile.TemporaryDirectory(prefix="gx_v39_sniff_") as td:
            root = Path(td)
            s_sn, r_sn = open_v3_workspace(root / "ws_sniff", gpu_slots_db=root / "gpu.db")
            try:
                (s_sn.work_dir / "read_in.py").write_text(
                    "import argparse\nfrom pathlib import Path\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--data', type=Path, required=True); ap.add_argument('--out', type=Path, required=True)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'ok.txt').write_text(a.data.name)\n",
                    encoding="utf-8",
                )
                art_sn = s_sn.artifacts.seal(r_sn, b'{"hello": 1}\n' + b" " * 4096, media_type="application/octet-stream")
                spec_sn = s_sn.catalog.resolve_method("read_in.py", work_dir=s_sn.work_dir, input_roles=["data"])
                assert spec_sn is not None
                orig_read_bytes = Path.read_bytes
                blob_p = s_sn.artifacts.blob_path(art_sn.ref, run_id=r_sn).resolve()
                def _guard_read_bytes(self_p: Path) -> bytes:
                    if self_p.resolve() == blob_p:
                        raise AssertionError("catalog header sniff must not call full Path.read_bytes() on blob!")
                    return orig_read_bytes(self_p)
                with mock.patch.object(Path, "read_bytes", _guard_read_bytes):
                    bc = spec_sn.to_bound_call(
                        run_id=r_sn, op_id="op_sniff", edges=[{"role": "data", "ref": art_sn.ref}],
                        params=None, ops=None, artifacts=s_sn.artifacts, store=s_sn.store,
                        budget_ref=s_sn.budget_ref, work_dir=s_sn.work_dir,
                    )
                self.assertEqual(bc.inputs[0].output, "data.json")
            finally:
                s_sn.close(); s_sn.store.close()

    def test_02_item_level_cache_hit_code_invalidation_tamper_and_2b_retraction_cascade(self) -> None:
        """End-to-end 2B test: cross-project superset hits, post-commit retraction cascade, pre-hit block, same-DB reuse & ops.reuse=False."""
        item_method_src = """
import argparse, hashlib, json, sys
from pathlib import Path
sys.path.insert(0, %r)
from _item_cache import code_fingerprint, compute_item_key, lookup_items, store_items

GX_METHOD_SPEC = {
    "id": "item-cache-demo@1",
    "tier": "general",
    "reusable": True,
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "scores.json"}, {"name": "summary.json"}],
    "parameter_defaults": {"items": "a,b,c", "scale": 2},
}

ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True, type=Path)
ap.add_argument("--items", default="a,b,c")
ap.add_argument("--scale", type=int, default=2)
ap.add_argument("--out", required=True, type=Path)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
base_val = int(a.data.read_text(encoding="utf-8").strip())
data_sha = hashlib.sha256(a.data.read_bytes()).hexdigest()
c_sha = code_fingerprint([Path(__file__), Path(%r) / "_item_cache.py"])
names = [x.strip() for x in a.items.split(",") if x.strip()]
k_by = {nm: compute_item_key("item-cache-demo@1", {"code_sha": c_sha, "data_sha": data_sha, "scale": a.scale, "item": nm}) for nm in names}
hits, origins = lookup_items("item-cache-demo@1", list(k_by.values()))
scores, fresh = {}, {}
computed = []
for nm in names:
    k = k_by[nm]
    if k in hits:
        scores[nm] = hits[k]["score"]
    else:
        sc = (base_val + ord(nm[0])) * a.scale
        scores[nm] = sc
        fresh[k] = {"score": sc}
        computed.append(nm)
store_items("item-cache-demo@1", fresh)
(a.out / "scores.json").write_text(json.dumps(scores, sort_keys=True), encoding="utf-8")
summary = {
    "status": "SUCCEEDED",
    "n_items": len(names),
    "computed": computed,
    "item_cache_hits": len(names) - len(computed),
    **({"item_cache_origins": origins} if origins else {}),
    "gx_metrics": {"item_cache_hits": len(names) - len(computed), "n_computed": len(computed)},
}
(a.out / "summary.json").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
""" % (str(_BIO_DIR), str(_BIO_DIR))

        with tempfile.TemporaryDirectory(prefix="gx_v39_ic_") as td:
            root = Path(td)
            st_home = root / "station"
            st_home.mkdir()
            prim = root / "item_cache_demo.py"
            prim.write_text(item_method_src, encoding="utf-8")
            dfile = root / "base.txt"
            dfile.write_text("10\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                s1, r1 = open_v3_workspace(root / "proj1", gpu_slots_db=root / "gpu.db")
                s2, r2 = open_v3_workspace(root / "proj2", gpu_slots_db=root / "gpu.db")
                s3, r3 = open_v3_workspace(root / "proj3", gpu_slots_db=root / "gpu.db")
                try:
                    # 1. Project 1 runs subset {a, b, c} -> 0 hits, computes all 3 and writes item_cache!
                    ref1 = _ingest_data_files(s1, [dfile])[0]["ref"]
                    res1 = s1.gx_run(str(prim), inputs=[{"role": "data", "ref": ref1}], params={"items": "a,b,c"})
                    self.assertEqual(res1["status"], "SUCCEEDED", res1)
                    sum1 = s1.artifacts.read_json(res1["outputs"]["summary.json"], run_id=r1)
                    self.assertEqual(sum1["item_cache_hits"], 0)
                    self.assertEqual(sum1["computed"], ["a", "b", "c"])

                    # 2. Project 2 runs superset {a, b, c, d, e} -> whole-job misses, item-cache hits 3/5!
                    ref2 = _ingest_data_files(s2, [dfile])[0]["ref"]
                    res2 = s2.gx_run(str(prim), inputs=[{"role": "data", "ref": ref2}], params={"items": "a,b,c,d,e"})
                    self.assertEqual(res2["status"], "SUCCEEDED", res2)
                    self.assertFalse(res2.get("reused", False))
                    sum2 = s2.artifacts.read_json(res2["outputs"]["summary.json"], run_id=r2)
                    self.assertEqual(sum2["item_cache_hits"], 3)
                    self.assertEqual(sum2["computed"], ["d", "e"])
                    self.assertEqual(len(sum2.get("item_cache_origins") or ()), 1)
                    scores1 = s1.artifacts.read_json(res1["outputs"]["scores.json"], run_id=r1)
                    scores2 = s2.artifacts.read_json(res2["outputs"]["scores.json"], run_id=r2)
                    for k_ok in ("a", "b", "c"):
                        self.assertEqual(scores2[k_ok], scores1[k_ok])

                    # 2b. ops={"reuse": False} disables item-level reuse even when GX_AUTO_REUSE=1!
                    res2_off = s2.gx_run(str(prim), inputs=[{"role": "data", "ref": ref2}], params={"items": "a,b,d,f"}, ops={"reuse": False})
                    sum2_off = s2.artifacts.read_json(res2_off["outputs"]["summary.json"], run_id=r2)
                    self.assertEqual(sum2_off["item_cache_hits"], 0)
                    self.assertEqual(sum2_off["computed"], ["a", "b", "d", "f"])

                    # 2c. Same-DB item-cache reuse (Project 1 second job reuses 'c' produced ONLY by Project 1 first job -> 0 cycle error!)
                    res1_b = s1.gx_run(str(prim), inputs=[{"role": "data", "ref": ref1}], params={"items": "c,z"})
                    sum1_b = s1.artifacts.read_json(res1_b["outputs"]["summary.json"], run_id=r1)
                    self.assertEqual(sum1_b["item_cache_hits"], 1)
                    self.assertEqual(sum1_b["computed"], ["z"])
                    self.assertEqual(sum1_b["item_cache_origins"][0]["source_db"], str(s1.store.path.resolve()))
                    self.assertTrue(s1.gx_publish("Same-DB valid", refs=[res1_b["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])

                    # 3. Project 2 publishes SUPPORTED citing scores.json BEFORE retraction -> SEALS!
                    s2_scores_ref = res2["outputs"]["scores.json"]
                    s2.gx_send("board", "Item-cached superset supports H_ep", refs=[s2_scores_ref], hypothesis_id="H_ep", relation="supports", observation={"observation_id": "obs_ic", "output_ref": s2_scores_ref})
                    pub2_ok = s2.gx_publish("Valid before P1 retraction", refs=[s2_scores_ref], claims=["H_ep"], verdict="SUPPORTED")
                    self.assertTrue(pub2_ok["sealed"], pub2_ok)

                    # 4. Tampered item_cache record fails closed on Project 3 (use superset a,b,c,w so whole-job cache misses!)
                    ic_files = [p for p in (st_home / "item_cache").rglob("*.json") if p.name != "_fp_cache.json"]
                    self.assertGreaterEqual(len(ic_files), 5)
                    tampered_p = ic_files[0]
                    orig_txt = tampered_p.read_text(encoding="utf-8")
                    tdoc = json.loads(orig_txt)
                    tdoc["value"]["score"] = -999999
                    tampered_p.write_text(json.dumps(tdoc), encoding="utf-8")
                    ref3 = _ingest_data_files(s3, [dfile])[0]["ref"]
                    res3_t = s3.gx_run(str(prim), inputs=[{"role": "data", "ref": ref3}], params={"items": "a,b,c,w"})
                    self.assertFalse(res3_t.get("reused", False))
                    sum3_t = s3.artifacts.read_json(res3_t["outputs"]["summary.json"], run_id=r3)
                    sc3_t = s3.artifacts.read_json(res3_t["outputs"]["scores.json"], run_id=r3)
                    self.assertNotIn(-999999, sc3_t.values())
                    self.assertLessEqual(sum3_t["item_cache_hits"], 3)
                    tampered_p.write_text(orig_txt, encoding="utf-8")

                    # 5. POST-COMMIT CROSS-PROJECT RETRACTION CASCADE (Council 2B core guarantee!):
                    # Retract Project 1's input source AFTER Project 2 already committed!
                    s1.gx_send("board", "Retract bad base.txt in P1", retract_ref=[ref1], retract_reason="contaminated_pdb")
                    brd2 = fold_with_provenance(s2.store, s2.artifacts, r2)
                    self.assertEqual(brd2["issues"]["default"]["observations"]["obs_ic"]["retraction_status"], "RETRACTED")
                    pub2_after = s2.gx_publish("Trying to endorse H_ep after P1 retraction", refs=[s2_scores_ref], claims=["H_ep"], verdict="SUPPORTED")
                    self.assertFalse(pub2_after["sealed"], "Post-commit P1 retraction MUST block P2 SUPPORTED!")
                    # Same-DB reuse in P1 also retracts!
                    self.assertFalse(s1.gx_publish("Same-DB retracted", refs=[res1_b["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])

                    # 6. Pre-hit retraction block: fresh Project 3 run for P1-only items gets 0 hits from P1!
                    # (Ensure P3 item 'z' came ONLY from P1 -> must recompute 'z'!)
                    res3_after = s3.gx_run(str(prim), inputs=[{"role": "data", "ref": ref3}], params={"items": "z"})
                    sum3_after = s3.artifacts.read_json(res3_after["outputs"]["summary.json"], run_id=r3)
                    self.assertEqual(sum3_after["item_cache_hits"], 0)
                    self.assertEqual(sum3_after["computed"], ["z"])

                    # 7. Code SHA invalidation: editing method file invalidates ALL prior item cache hits!
                    prim.write_text(item_method_src + "\n# code change\n", encoding="utf-8")
                    res3_code = s3.gx_run(str(prim), inputs=[{"role": "data", "ref": ref3}], params={"items": "z"})
                    sum3_code = s3.artifacts.read_json(res3_code["outputs"]["summary.json"], run_id=r3)
                    self.assertEqual(sum3_code["item_cache_hits"], 0)

                    # 8. Blind sandbox isolation: blind seat cannot see GX_STATION_HOME or read item_cache!
                    bl = s2.gx_delegate("Blind check", refs=[], blind=True)
                    ex_bl = s2.gx_exec(f'printf "ST=%s\\n" "${{GX_STATION_HOME:-NONE}}" && ls {st_home / "item_cache"} 2>&1 || true', seat_id=bl["seat_id"])
                    self.assertIn("ST=NONE", ex_bl["stdout"], ex_bl)
                    self.assertNotIn("item-cache-demo", ex_bl["stdout"], ex_bl)
                finally:
                    s1.close(); s1.store.close()
                    s2.close(); s2.store.close()
                    s3.close(); s3.store.close()

    def test_03_esm2_3b_sidecarless_loader_and_hot_weights_long_socket_path(self) -> None:
        # 1. Verify _load_esm2_model falls back cleanly to load_model_and_alphabet_core(regression_data=None) + bf16 when sidecar absent
        import bio_score_variants as bsv

        called: dict[str, object] = {}

        class _FakeModel:
            def to(self, *a, **kw):
                called["to_args"] = (a, kw)
                return self

            def eval(self):
                called["eval"] = True
                return self

        fake_esm_pre = types.SimpleNamespace(
            load_model_and_alphabet_local=lambda _p: (_ for _ in ()).throw(AssertionError("must not call local loader when sidecar absent")),
            load_model_and_alphabet_core=lambda name, data, regression_data=None: (called.update({"name": name, "data": data, "regression_data": regression_data}), (_FakeModel(), "ALPH"))[1],
        )
        fake_esm = types.SimpleNamespace(pretrained=fake_esm_pre)
        fake_torch = types.SimpleNamespace(
            bfloat16="bf16_tok",
            float16="fp16_tok",
            serialization=types.SimpleNamespace(add_safe_globals=lambda _x: None),
            cuda=types.SimpleNamespace(is_bf16_supported=lambda: True),
            load=lambda p, map_location="cpu", weights_only=False: {"loaded": Path(p).name, "weights_only": weights_only},
        )
        with tempfile.TemporaryDirectory(prefix="gx_v39_esm_") as td:
            ckpt = Path(td) / "esm2_t36_3B_UR50D.pt"
            ckpt.write_bytes(b"fake")
            with mock.patch.dict(sys.modules, {"esm": fake_esm, "torch": fake_torch}):
                _m, alp = bsv._load_esm2_model(ckpt, "cuda", use_low_prec=True)
        self.assertEqual(alp, "ALPH")
        self.assertEqual(called["name"], "esm2_t36_3B_UR50D")
        self.assertIsNone(called["regression_data"])
        self.assertEqual(called["to_args"], ((), {"device": "cuda", "dtype": "bf16_tok"}))
        self.assertTrue(called["eval"])

        # 2. Verify HotWeightsServer & HotWeightsClient handle >130-byte Linux workspace socket paths cleanly!
        with tempfile.TemporaryDirectory(prefix="gx_v39_hw_") as td:
            deep = Path(td) / ("nested_science_workspace_" * 5) / "hot_weights_service.sock"
            self.assertGreater(len(str(deep.resolve()).encode("utf-8")), 130)
            norm = normalize_socket_path(deep)
            self.assertLessEqual(len(str(norm).encode("utf-8")), 100)
            self.assertTrue(str(norm).startswith(f"/tmp/gx_hw_{os.getuid()}_"))
            self.assertEqual(norm, normalize_socket_path(deep))
            cli = HotWeightsClient(deep, service_name="long_path_svc", handler="echo", idle_seconds=10.0, use_gpu=False)
            self.assertEqual(cli.socket_path, norm)
            try:
                st = cli.ensure_started(startup_timeout=10.0)
                self.assertTrue(st["ok"])
                self.assertEqual(stat.S_IMODE(norm.stat().st_mode), 0o600)
                r = cli.infer({"variant": "A:E104K"})
                self.assertTrue(r["ok"])
                self.assertEqual(r["result"]["echo"], {"variant": "A:E104K"})
            finally:
                cli.shutdown()
            # Clean up temporary /tmp lockfiles after shutdown
            for extra_p in (cli.socket_path, cli.lock_path, cli.start_lock_path):
                extra_p.unlink(missing_ok=True)

    def test_04_codex_r1_closures_p0_async_2hop_partial_pool_promoted_heldout_and_fuzz(self) -> None:
        """Closes ALL Codex R1 findings: P0-01 retry/publish guard, P1-01 async+cross-run+2-hop+partial producer, P1-02 pool reload, P1-03 promoted_origin, P1-04 heldout_seeds, P2-05 60-trial fuzz."""
        import random
        import bio_score_variants as bsv
        from gx_core.errors import SchemaInvalid
        from gx_core.v3.cli import continue_v3_run
        from gx_core.v3.evidence import resolve_validity, verify_external_origin_live

        item_src = """
import argparse, hashlib, json, sys
from pathlib import Path
sys.path.insert(0, %r)
from _item_cache import code_fingerprint, compute_item_key, lookup_items, store_items

GX_METHOD_SPEC = {
    "id": "r1-ic-demo@1", "tier": "general", "reusable": True,
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "scores.json"}, {"name": "summary.json"}],
    "parameter_defaults": {"items": "a,b", "partial": 0, "seed": 1},
}
ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True, type=Path)
ap.add_argument("--items", default="a,b")
ap.add_argument("--partial", type=int, default=0)
ap.add_argument("--seed", type=int, default=1)
ap.add_argument("--out", required=True, type=Path)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
dsha = hashlib.sha256(a.data.read_bytes()).hexdigest()
csha = code_fingerprint([Path(__file__), Path(%r) / "_item_cache.py"])
names = [x.strip() for x in a.items.split(",") if x.strip()]
k_by = {nm: compute_item_key("r1-ic-demo@1", {"c": csha, "d": dsha, "s": a.seed, "i": nm}) for nm in names}
hits, origins = lookup_items("r1-ic-demo@1", list(k_by.values()))
scores, fresh = {}, {}
for nm in names:
    k = k_by[nm]
    if k in hits:
        scores[nm] = hits[k]["v"]
    else:
        scores[nm] = ord(nm[0]) + a.seed
        fresh[k] = {"v": scores[nm]}
store_items("r1-ic-demo@1", fresh)
(a.out / "scores.json").write_text(json.dumps(scores, sort_keys=True), encoding="utf-8")
summary = {
    "status": "PARTIAL" if a.partial else "SUCCEEDED",
    "n_failed": 1 if a.partial else 0,
    "item_cache_hits": len(hits),
    **({"item_cache_origins": origins} if origins else {}),
}
(a.out / "summary.json").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
""" % (str(_BIO_DIR), str(_BIO_DIR))

        with tempfile.TemporaryDirectory(prefix="gx_v39_r1_") as td:
            root = Path(td)
            st_home = root / "station"
            st_home.mkdir()
            prim = root / "r1_ic.py"
            prim.write_text(item_src, encoding="utf-8")
            dfile = root / "d.txt"
            dfile.write_text("42\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                sa, ra = open_v3_workspace(root / "projA", gpu_slots_db=root / "gpu.db")
                sb, rb = open_v3_workspace(root / "projB", gpu_slots_db=root / "gpu.db")
                sc, rc = open_v3_workspace(root / "projC", gpu_slots_db=root / "gpu.db")
                try:
                    # 1. Partial producer (exit 0, summary status=PARTIAL) MUST NOT be reused by consumer!
                    ref_a = _ingest_data_files(sa, [dfile])[0]["ref"]
                    r_part = sa.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_a}], params={"items": "p", "partial": 1})
                    self.assertEqual(r_part["status"], "SUCCEEDED")
                    ref_b = _ingest_data_files(sb, [dfile])[0]["ref"]
                    r_b_miss = sb.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b}], params={"items": "p", "partial": 0})
                    self.assertEqual(sb.artifacts.read_json(r_b_miss["outputs"]["summary.json"], run_id=rb)["item_cache_hits"], 0)

                    # 2. Clean producer in A -> async wait=False in B (skipping _wait_job_slice!)
                    r_a = sa.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_a}], params={"items": "a,b"})
                    self.assertEqual(r_a["status"], "SUCCEEDED")
                    r_b_async = sb.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b}], params={"items": "a,b,c"}, wait=False)
                    done_b = sb.engine.wait(r_b_async["job_id"], timeout_seconds=20.0)
                    self.assertEqual(done_b["status"], "SUCCEEDED")

                    # P0-01: Persistent I/O failure during attachment MUST block global cache publish at ACTUAL station_memory/cache/index!
                    actual_idx = st_home / "station_memory" / "cache" / "index" / f"{r_b_async['science_key']}.json"
                    with mock.patch.object(sb.artifacts, "read_json", side_effect=OSError("transient_io")):
                        self.assertFalse(sb._attach_item_cache_origins(r_b_async["job_id"]))
                        sb._publish_job_cache_from_db(r_b_async["job_id"])
                    self.assertFalse(actual_idx.exists(), "Unattached job MUST NOT publish to station_memory/cache/index!")
                    self.assertEqual(sb.store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='job.reused' AND payload_json LIKE ?", (rb, f'%{r_b_async["job_id"]}%')).fetchone()[0], 0)

                    # 2-hop: C consumes 'c' from B (which consumed a,b from A!) BEFORE B ever ran _attach_item_cache_origins!
                    ref_c = _ingest_data_files(sc, [dfile])[0]["ref"]
                    r_c = sc.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_c}], params={"items": "c,d"})
                    self.assertEqual(sc.artifacts.read_json(r_c["outputs"]["summary.json"], run_id=rc)["item_cache_hits"], 1)
                    c_out = r_c["outputs"]["scores.json"]
                    sc.gx_send("board", "2-hop valid", refs=[c_out], hypothesis_id="H2H", relation="supports", observation={"observation_id": "o_2h", "output_ref": c_out})
                    self.assertTrue(sc.gx_publish("2-hop before retract", refs=[c_out], claims=["H2H"], verdict="SUPPORTED")["sealed"])

                    # P0-R2-03: Capture frozen external watermarks BEFORE B's durable attachment, after retracting A!
                    # First create a second clean run in B for genuine distinct-run cross-run reuse!
                    sb.gx_publish("Close B run 1", final=True, verdict="INCONCLUSIVE")
                    sb2, rb2, _ = continue_v3_run(root / "projB")
                    try:
                        self.assertNotEqual(rb2, rb)
                        # Genuine distinct-run cross-run reuse attaches cand_job_id on rb and succeeds BEFORE A retracts!
                        ref_b2 = _ingest_data_files(sb2, [dfile])[0]["ref"]
                        r_b2_reuse = sb2.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b2}], params={"items": "a,b,c"})
                        self.assertTrue(r_b2_reuse.get("reused"), r_b2_reuse)

                        # Now test P0-R2-03 on a fresh async job in B run 2 -> retract A -> frozen watermark BEFORE & AFTER attachment MUST BOTH be RETRACTED!
                        sa_extra = sa.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_a}], params={"items": "k"})
                        self.assertEqual(sa_extra["status"], "SUCCEEDED")
                        r_b2_async = sb2.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b2}], params={"items": "k,m"}, wait=False)
                        done_b2 = sb2.engine.wait(r_b2_async["job_id"], timeout_seconds=20.0)
                        self.assertEqual(done_b2["status"], "SUCCEEDED")
                        sa.gx_send("board", "Retract A", retract_ref=[ref_a], retract_reason="bad_A")
                        meta_b2_ic = {"source_kind": "item_cache", "source_db": str(sb2.store.path.resolve()), "source_run": rb2, "source_job": r_b2_async["job_id"]}
                        st_live_pre, _, wm_pre = verify_external_origin_live(meta_b2_ic, require_job=False)
                        self.assertEqual(st_live_pre, "RETRACTED")
                        st_froz_pre, _, _ = verify_external_origin_live(meta_b2_ic, require_job=False, external_watermarks=wm_pre)
                        self.assertEqual(st_froz_pre, "RETRACTED")
                        # Attach durable events on B2 (after wm_pre!), then re-check frozen watermark -> MUST STAY RETRACTED!
                        self.assertTrue(sb2._attach_item_cache_origins(r_b2_async["job_id"]))
                        st_froz_post, _, _ = verify_external_origin_live(meta_b2_ic, require_job=False, external_watermarks=wm_pre)
                        self.assertEqual(st_froz_post, "RETRACTED")

                        # B's recovery & 2-hop retraction into C
                        sb._reconcile_and_pump()
                        ev_cnt = sb.store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='job.reused' AND payload_json LIKE ?", (rb, f'%{r_b_async["job_id"]}%')).fetchone()[0]
                        self.assertGreater(ev_cnt, 0)
                        b_out = sb.artifacts.read_json(done_b["completion_ref"], run_id=rb)["outputs"]["scores.json"]["artifact_ref"]
                        self.assertEqual(resolve_validity(sb2.store, sb2.artifacts, [rb2, rb], [{"origin_run": rb, "ref": b_out}])[0], "RETRACTED")
                        self.assertEqual(fold_with_provenance(sc.store, sc.artifacts, rc)["issues"]["default"]["observations"]["o_2h"]["retraction_status"], "RETRACTED")
                        self.assertFalse(sc.gx_publish("2-hop after A retract", refs=[c_out], claims=["H2H"], verdict="SUPPORTED")["sealed"])
                    finally:
                        sb2.close(); sb2.store.close()

                    # 3. P1-03: Historical promoted_origin read-only backward compatibility!
                    sa_fresh_ref = sa.artifacts.seal(ra, b"promoted_ok", media_type="text/plain").ref
                    prom_meta = {"source_kind": "promoted_origin", "source_db": str(sa.store.path.resolve()), "source_run": ra, "source_ref": sa_fresh_ref}
                    self.assertEqual(verify_external_origin_live(prom_meta, require_job=False)[0], "VALID")
                    self.assertEqual(verify_external_origin_live(prom_meta, require_job=True)[0], "UNASSESSED")
                    sa.retract_source("prom_src", ref=sa_fresh_ref, reason="bad_prom")
                    self.assertEqual(verify_external_origin_live(prom_meta, require_job=False)[0], "RETRACTED")

                    # 4. P1-R2-03: heldout_seeds overlap + multi-seed-on-scalar rejection + clean execution + outbound cache exclusion!
                    sb_ho, rb_ho, _ = continue_v3_run(root / "projB")
                    try:
                        ref_b_ho = _ingest_data_files(sb_ho, [dfile])[0]["ref"]
                        with self.assertRaises(SchemaInvalid):
                            sb_ho.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b_ho}], params={"items": "h", "search_seeds": [1, 2], "heldout_seeds": [2, 3]})
                        with self.assertRaises(SchemaInvalid):
                            sb_ho.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b_ho}], params={"items": "h", "search_seeds": [1, 2], "heldout_seeds": [7, 8]})
                        r_ho1 = sb_ho.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b_ho}], params={"items": "h_only", "search_seeds": [1, 2], "heldout_seeds": [7]}, ops={"reuse": True})
                        self.assertEqual(r_ho1["status"], "SUCCEEDED", r_ho1)
                        self.assertFalse(r_ho1.get("reused", False))
                        self.assertEqual(sb_ho.artifacts.read_json(r_ho1["outputs"]["scores.json"], run_id=rb_ho)["h_only"], ord("h") + 7)
                        # Outbound cache exclusion: heldout MUST NOT write global cache index OR item_cache!
                        self.assertFalse((st_home / "station_memory" / "cache" / "index" / f"{r_ho1['science_key']}.json").exists())
                        r_ho2 = sb_ho.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_b_ho}], params={"items": "h_only", "search_seeds": [1, 2], "heldout_seeds": [7]}, ops={"reuse": True})
                        self.assertEqual(r_ho2["status"], "SUCCEEDED", r_ho2)
                        self.assertFalse(r_ho2.get("reused", False))
                        self.assertNotEqual(r_ho1["job_id"], r_ho2["job_id"])
                        # Ordinary consumer asking for h_only with seed=7 MUST get 0 item_cache hits (heldout never populated item_cache)!
                        r_ord = sc.gx_run(str(prim), inputs=[{"role": "data", "ref": ref_c}], params={"items": "h_only", "seed": 7})
                        self.assertFalse(r_ord.get("reused", False))
                        self.assertEqual(sc.artifacts.read_json(r_ord["outputs"]["summary.json"], run_id=rc)["item_cache_hits"], 0)
                    finally:
                        sb_ho.close(); sb_ho.store.close()
                finally:
                    sa.close(); sa.store.close()
                    sb.close(); sb.store.close()
                    sc.close(); sc.store.close()

            # 5. P1-02: Batch model pool invalidates & reloads when checkpoint file changes on disk!
            sroot = root / "sroot"
            ck_p = sroot / "GX-harness/models/esm/esm2_t33_650M_UR50D/esm2_t33_650M_UR50D.pt"
            ck_p.parent.mkdir(parents=True, exist_ok=True)
            ck_p.write_bytes(b"weights_v1")
            esm_pool, mpnn_pool, ckpt_loads = {}, {}, {}
            chains = {"A": {"seq": "ACDEFGHIK", "auth_to_idx": {str(i + 1): i for i in range(9)}}}
            load_vals = [1.25, -3.5]
            def _fake_load(p, dev, use_low_prec=False):
                return (load_vals.pop(0), "ALP")
            def _fake_score(m, alp, ch, vs, dev, lp_cache=None):
                return {vid: float(m) for vid, _ in vs}
            fake_torch = types.SimpleNamespace(cuda=types.SimpleNamespace(is_bf16_supported=lambda: False, empty_cache=lambda: None))
            with mock.patch.dict(os.environ, {"GX_ITEM_CACHE": "0"}), \
                 mock.patch.dict(sys.modules, {"torch": fake_torch}), \
                 mock.patch.object(bsv, "_load_esm2_model", side_effect=_fake_load), \
                 mock.patch.object(bsv, "_score_esm2_loaded", side_effect=_fake_score):
                r_w1 = bsv._score_one_item(
                    chains=chains, structure=None, variants=[("A:A1G", [{"chain": "A", "wt": "A", "pos": 1, "ins": "", "mut": "G", "token": "A:A1G"}])],
                    req_models=["esm2_650m"], partner_chains="", num_orders=1, seed=1, device="cpu",
                    hroot=root, sroot=sroot, esm_pool=esm_pool, mpnn_pool=mpnn_pool, ckpt_loads=ckpt_loads,
                )
                ck_p.write_bytes(b"weights_v2_replaced")
                r_w2 = bsv._score_one_item(
                    chains=chains, structure=None, variants=[("A:C2G", [{"chain": "A", "wt": "C", "pos": 2, "ins": "", "mut": "G", "token": "A:C2G"}])],
                    req_models=["esm2_650m"], partner_chains="", num_orders=1, seed=1, device="cpu",
                    hroot=root, sroot=sroot, esm_pool=esm_pool, mpnn_pool=mpnn_pool, ckpt_loads=ckpt_loads,
                )
            self.assertEqual(r_w1["esm2_650m_llr"]["A:A1G"], 1.25)
            self.assertEqual(r_w2["esm2_650m_llr"]["A:C2G"], -3.5)
            self.assertEqual(ckpt_loads["esm2_650m"], 2)

            # 6. P2-05: 60-trial randomized cross-project ancestry & retraction fuzz test on surviving provenance interfaces
            rng = random.Random(20260309)
            sf1, rf1 = open_v3_workspace(root / "fuzz1", gpu_slots_db=root / "gpu.db")
            sf2, rf2 = open_v3_workspace(root / "fuzz2", gpu_slots_db=root / "gpu.db")
            try:
                for t in range(60):
                    payload = b"same_bytes_fuzz" if (t % 3 == 0) else f"fuzz_{t}".encode()
                    a_ref = sf1.artifacts.seal(rf1, payload, media_type="text/plain").ref
                    sf1.record_source(f"fs_{t}", a_ref)
                    mode = rng.choice(["valid", "retract_src", "missing_db"])
                    if mode == "retract_src":
                        sf1.retract_source(f"fs_{t}", ref=a_ref, reason="fuzz_retract")
                    meta_f = {
                        "source_kind": "promoted_origin",
                        "source_db": str((root / "nope.db") if mode == "missing_db" else sf1.store.path.resolve()),
                        "source_run": rf1, "source_ref": a_ref,
                    }
                    b_ref = sf2.artifacts.seal(rf2, f"derived_{t}".encode(), media_type="text/plain").ref
                    with sf2.store.tx():
                        sf2.store.append(rf2, "job.reused", "engine", {"reused_from_global_cache": True, "ref": b_ref, "origin_meta": meta_f}, subject_id=b_ref)
                    st_got = resolve_validity(sf2.store, sf2.artifacts, [rf2], [{"origin_run": rf2, "ref": b_ref}])[0]
                    want = {"valid": "VALID", "retract_src": "RETRACTED", "missing_db": "UNASSESSED"}[mode]
                    self.assertEqual(st_got, want, f"trial {t} mode={mode}")
            finally:
                sf1.close(); sf1.store.close()
                sf2.close(); sf2.store.close()

    def test_05_codex_r2_all_p0_and_p1_counterexamples_closed(self) -> None:
        """Directly reproduces & proves closure of ALL Codex R2 P0/P1 counterexamples: P0-R2-01 (A&B), P0-R2-02, P1-R2-01, P1-R2-02, P1-R2-04, P1-R2-05, P1-R2-06, P1-R2-07, P1-R2-08."""
        import shutil
        import time as _time
        from _item_cache import file_fingerprint
        from gx_core.v3.evidence import resolve_validity

        with tempfile.TemporaryDirectory(prefix="gx_v39_r2_") as td:
            root = Path(td)
            # 1. P0-R2-01 Counterexample A & B: Foreground 1s slice + concurrent command MUST NOT lose or misattribute out/result.txt!
            s_ex, r_ex = open_v3_workspace(root / "ws_exec", gpu_slots_db=root / "gpu.db")
            try:
                in_a = s_ex.artifacts.seal(r_ex, b"42\n", media_type="text/plain").ref
                in_b = s_ex.artifacts.seal(r_ex, b"99\n", media_type="text/plain").ref
                s_ex.record_source("srcA", in_a)
                s_ex.record_source("srcB", in_b)
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r1 = s_ex.gx_exec("sleep 1.8 && echo 42 > out/result.txt", inputs={"result.txt": [in_a]})
                self.assertTrue(r1.get("still_running"), r1)
                # Concurrent Command 2 with unrelated input B MUST NOT steal Command 1's output!
                r2 = s_ex.gx_exec("sleep 0.3", inputs={"*": [in_b]})
                self.assertEqual(r2["sealed_outputs"], [], r2)
                # Wait for Command 1 via a REOPENED fresh session (proving crash/restart durability!)
                s_ex2, _ = open_v3_workspace(root / "ws_exec", run_id=r_ex, gpu_slots_db=root / "gpu.db")
                try:
                    w1 = s_ex2.gx_exec(f"wait:{r1['job_id']}")
                    self.assertEqual(w1["jobs"][r1["job_id"]]["status"], "SUCCEEDED")
                    self.assertEqual((s_ex2.work_dir / "out" / "result.txt").read_text(encoding="utf-8").strip(), "42")
                    s_ex2.retract_source("srcA", ref=in_a, reason="bad_A")
                    s_ex2.gx_send("board", "Cite result", refs=["out/result.txt"], hypothesis_id="H_ex", relation="supports", observation={"observation_id": "o_ex", "output_ref": "out/result.txt"})
                    self.assertFalse(s_ex2.gx_publish("Should block after A withdrawn", refs=["out/result.txt"], claims=["H_ex"], verdict="SUPPORTED")["sealed"])
                finally:
                    s_ex2.close(); s_ex2.store.close()
            finally:
                s_ex.close(); s_ex.store.close()

            # 2. P0-R2-02 (omitted item_cache_origins) + P1-R2-01 (same-DB producer blob loss) + P1-R2-02 (contradictory JSONL) + P1-R2-04 (item_only) + P1-R2-06 (missing external DB no RecursionError) + P1-R2-07 (GX_ITEM_CACHE=0) + P1-R2-08 (op_id volatile env replay)
            st_home = root / "st_r2"
            st_home.mkdir()
            dep_file = root / "ext_gen.txt"
            dep_file.write_text("1", encoding="utf-8")
            m_src = """
import argparse, hashlib, json, sys
from pathlib import Path
sys.path.insert(0, %r)
from _item_cache import code_fingerprint, compute_item_key, lookup_items, store_items
GX_METHOD_SPEC = {
    "id": "r2-item-only@1", "tier": "general", "reusable": "item_only",
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "scores.json"}, {"name": "summary.json"}],
    "parameter_defaults": {"items": "x", "omit_origins": 0, "bad_jsonl": 0},
}
ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True, type=Path)
ap.add_argument("--items", default="x")
ap.add_argument("--omit-origins", type=int, default=0)
ap.add_argument("--bad-jsonl", type=int, default=0)
ap.add_argument("--out", required=True, type=Path)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
gen = int(Path(%r).read_text(encoding="utf-8").strip())
dsha = hashlib.sha256(a.data.read_bytes()).hexdigest()
csha = code_fingerprint([Path(__file__), Path(%r) / "_item_cache.py"])
names = [x.strip() for x in a.items.split(",") if x.strip()]
k_by = {nm: compute_item_key("r2-item-only@1", {"c": csha, "d": dsha, "gen": gen, "i": nm}) for nm in names}
hits, origins = lookup_items("r2-item-only@1", list(k_by.values()))
scores, fresh = {}, {}
for nm in names:
    k = k_by[nm]
    if k in hits: scores[nm] = hits[k]["v"]
    else: scores[nm] = 100 * gen + ord(nm[0]); fresh[k] = {"v": scores[nm]}
store_items("r2-item-only@1", fresh)
(a.out / "scores.json").write_text(json.dumps(scores), encoding="utf-8")
if a.bad_jsonl:
    (a.out / "results.jsonl").write_text(json.dumps({"item_id": "x", "status": "FAILED"}) + "\\n", encoding="utf-8")
summary = {"status": "SUCCEEDED", "n_failed": 0, "item_cache_hits": len(hits)}
if origins and not a.omit_origins:
    summary["item_cache_origins"] = origins
(a.out / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
""" % (str(_BIO_DIR), str(dep_file), str(_BIO_DIR))
            m_py = root / "r2_item_only.py"
            m_py.write_text(m_src, encoding="utf-8")
            df = root / "d2.txt"
            df.write_text("hello\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                s1, r1 = open_v3_workspace(root / "p1", gpu_slots_db=root / "gpu.db")
                s2, r2 = open_v3_workspace(root / "p2", gpu_slots_db=root / "gpu.db")
                try:
                    ref1 = _ingest_data_files(s1, [df])[0]["ref"]
                    ref2 = _ingest_data_files(s2, [df])[0]["ref"]
                    # P1-R2-02: Contradictory producer (summary SUCCEEDED but results.jsonl has FAILED) -> 0 hits!
                    r_badj = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "badj", "bad_jsonl": 1})
                    self.assertEqual(r_badj["status"], "SUCCEEDED")
                    r_c_badj = s2.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref2}], params={"items": "badj"})
                    self.assertEqual(s2.artifacts.read_json(r_c_badj["outputs"]["summary.json"], run_id=r2)["item_cache_hits"], 0)

                    # P1-R2-07: GX_ITEM_CACHE=0 survives ComputeEngine boundary (0 writes, 0 hits)!
                    with mock.patch.dict(os.environ, {"GX_ITEM_CACHE": "0"}):
                        r_off1 = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "noic"})
                        self.assertEqual(r_off1["status"], "SUCCEEDED")
                    r_off2 = s2.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref2}], params={"items": "noic"})
                    self.assertEqual(s2.artifacts.read_json(r_off2["outputs"]["summary.json"], run_id=r2)["item_cache_hits"], 0)

                    # P1-R2-04: reusable="item_only" never bypasses checkpoint/gen invalidation on identical requests!
                    r_g1 = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "g"})
                    self.assertEqual(s1.artifacts.read_json(r_g1["outputs"]["scores.json"], run_id=r1)["g"], 100 + ord("g"))
                    dep_file.write_text("2", encoding="utf-8")
                    r_g2 = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "g"})
                    self.assertEqual(s1.artifacts.read_json(r_g2["outputs"]["scores.json"], run_id=r1)["g"], 200 + ord("g"))
                    dep_file.write_text("1", encoding="utf-8")

                    # P0-R2-02: Missing item_cache_origins when item_cache_hits > 0 -> UNASSESSED & blocks SUPPORTED!
                    r_omit = s2.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref2}], params={"items": "g", "omit_origins": 1})
                    o_omit = r_omit["outputs"]["scores.json"]
                    self.assertEqual(resolve_validity(s2.store, s2.artifacts, [r2], [{"origin_run": r2, "ref": o_omit}])[0], "UNASSESSED")
                    s2.gx_send("board", "Omit", refs=[o_omit], hypothesis_id="H_om", relation="supports", observation={"observation_id": "o_om", "output_ref": o_omit})
                    self.assertFalse(s2.gx_publish("Should block omitted origins", refs=[o_omit], claims=["H_om"], verdict="SUPPORTED")["sealed"])

                    # P1-R2-08: Fixed op_id replay succeeds even when GX_STATION_HOME or GX_AUTO_REUSE changes!
                    r_op1 = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "opx"}, op_id="fixed_op_v39")
                    with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(root / "other_station"), "GX_AUTO_REUSE": "0"}):
                        r_op2 = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "opx"}, op_id="fixed_op_v39")
                    self.assertEqual(r_op1["job_id"], r_op2["job_id"])

                    # P1-R2-01: Same-DB producer blob loss -> UNASSESSED & blocks SUPPORTED!
                    r_s_prod = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "loc1"})
                    r_s_cons = s1.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref1}], params={"items": "loc1,loc2"})
                    self.assertEqual(s1.artifacts.read_json(r_s_cons["outputs"]["summary.json"], run_id=r1)["item_cache_hits"], 1)
                    s1.artifacts.blob_path(r_s_prod["outputs"]["scores.json"], run_id=r1).unlink()
                    self.assertEqual(resolve_validity(s1.store, s1.artifacts, [r1], [{"origin_run": r1, "ref": r_s_cons["outputs"]["scores.json"]}])[0], "UNASSESSED")
                    self.assertFalse(s1.gx_publish("Same-DB blob lost", refs=[r_s_cons["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])

                    # P1-R2-06: Unavailable external DB MUST NOT block or recurse on unrelated VALID publication!
                    r_ext_ok = s2.gx_run(str(m_py), inputs=[{"role": "data", "ref": ref2}], params={"items": "g,z2"})
                    self.assertGreaterEqual(s2.artifacts.read_json(r_ext_ok["outputs"]["summary.json"], run_id=r2)["item_cache_hits"], 1)
                    clean_ref = s2.artifacts.seal(r2, b"independent_valid", media_type="text/plain").ref
                    s2.gx_send("board", "Clean", refs=[clean_ref], hypothesis_id="H_ind", relation="supports", observation={"observation_id": "o_ind", "output_ref": clean_ref}, issue="indep")
                    s1.close(); s1.store.close()
                    shutil.rmtree(root / "p1")
                    pub_ind = s2.gx_publish("Independent valid while P1 gone", refs=[clean_ref], claims=["H_ind"], verdict="SUPPORTED", issue="indep")
                    self.assertTrue(pub_ind["sealed"], pub_ind)
                finally:
                    try: s1.close(); s1.store.close()
                    except Exception: pass
                    s2.close(); s2.store.close()

            # 3. P1-R2-05: 11 MiB in-place interior edit with restored mtime MUST produce a distinct file_fingerprint!
            big = root / "big11m.pt"
            big.write_bytes(b"A" * (11 * 1024 * 1024))
            fp1 = file_fingerprint(big)
            st_orig = big.stat()
            _time.sleep(0.01)
            with big.open("r+b") as fh:
                fh.seek(5 * 1024 * 1024)
                fh.write(b"Z" * 32)
            os.utime(big, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
            fp2 = file_fingerprint(big)
            self.assertNotEqual(fp1["sha256"], fp2["sha256"])

            # 4. P2-R2-01 (weakref proves evicted ESM model freed before next load) & P2-R2-06 (duplicate position rejected)
            import weakref
            import bio_score_variants as bsv
            import bio_physics_energy as bpe
            with self.assertRaises(ValueError):
                bsv._validate_and_canon_esm_pts({"A": {"seq": "ACDEF", "auth_to_idx": {"1": 0}}}, [{"chain": "A", "wt": "A", "pos": 1, "ins": "", "mut": "G", "token": "A:A1G"}, {"chain": "A", "wt": "A", "pos": 1, "ins": "", "mut": "V", "token": "A:A1V"}])
            with self.assertRaises(ValueError):
                bpe._parse_variants(None, "A:A1G+A:A1V")
            sroot = root / "sr_ev"
            for rel_ck in ("GX-harness/models/esm/esm2_t33_650M_UR50D/esm2_t33_650M_UR50D.pt", "GX-harness/models/iggm/esm2_t36_3B_UR50D.pt"):
                p_ck = sroot / rel_ck
                p_ck.parent.mkdir(parents=True, exist_ok=True)
                p_ck.write_bytes(b"ckpt_" + rel_ck.encode())
            class _TrackObj:
                pass
            refs_seen: list[weakref.ref] = []
            evicted_before_second = {"freed": False}
            def _load_track(_p, _dev, use_low_prec=False):
                if refs_seen:
                    evicted_before_second["freed"] = (refs_seen[0]() is None)
                obj = _TrackObj()
                refs_seen.append(weakref.ref(obj))
                return (obj, "ALP")
            fake_cuda_torch = types.SimpleNamespace(cuda=types.SimpleNamespace(is_bf16_supported=lambda: True, empty_cache=lambda: None, mem_get_info=lambda: (2 * 1024**3, 16 * 1024**3)))
            orig_load, orig_score = bsv._load_esm2_model, bsv._score_esm2_loaded
            bsv._load_esm2_model = _load_track
            bsv._score_esm2_loaded = lambda *_a, **_kw: {"A:A1G": 0.5}
            try:
                with mock.patch.dict(os.environ, {"GX_ITEM_CACHE": "0"}), mock.patch.dict(sys.modules, {"torch": fake_cuda_torch}):
                    bsv._score_one_item(
                        chains={"A": {"seq": "ACDEF", "auth_to_idx": {"1": 0}}}, structure=None,
                        variants=[("A:A1G", [{"chain": "A", "wt": "A", "pos": 1, "ins": "", "mut": "G", "token": "A:A1G"}])],
                        req_models=["esm2_650m", "esm2_3b"], partner_chains="", num_orders=1, seed=1, device="cuda",
                        hroot=root, sroot=sroot, esm_pool={}, mpnn_pool={}, ckpt_loads={},
                    )
            finally:
                bsv._load_esm2_model, bsv._score_esm2_loaded = orig_load, orig_score
            self.assertTrue(evicted_before_second["freed"], "Evicted ESM model must be freed before loading esm2_3b!")

    def test_06_tier1_tier2_scientific_provenance_heldout_and_concurrency(self) -> None:
        """Verifies Tier 1 cooperative shell speed/concurrency + Tier 2 item-cache, R15, heldout_seeds & embedded-semicolon invariants."""
        import ast
        import io
        import time as _time
        from gx_core.errors import IdempotencyConflict, SchemaInvalid
        from gx_core.v3.catalog import _WS_LAUNCHER_SRC
        from gx_core.v3.evidence import is_partial_output_file, resolve_retraction, resolve_validity, verify_external_origin_live

        # 0. Zero embedded Python semicolons & valid compilation of embedded Python sources
        def _count_semis(src: str) -> int:
            return sum(1 for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type == tokenize.OP and t.string == ";")

        compile(_WS_LAUNCHER_SRC, "ws_launcher.py", "exec")
        self.assertEqual(_count_semis(_WS_LAUNCHER_SRC), 0, "Embedded semicolons in ws_launcher.py")
        for pyf in sorted((_GX_H / "gx_core" / "v3").glob("*.py")):
            tree = ast.parse(pyf.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and ";" in node.value and ("import " in node.value or "def " in node.value or "exec(" in node.value):
                    try:
                        ast.parse(node.value)
                    except SyntaxError:
                        continue
                    self.assertEqual(_count_semis(node.value), 0, f"Embedded semicolons in {pyf.name}:{node.lineno}")

        with tempfile.TemporaryDirectory(prefix="gx_v39_t6_") as td:
            root = Path(td)

            # 1. Tier 1 cooperative gx_exec: non-blocking concurrency, identical rewrite lineage, oversized warning, rm, interrupted timeout/cancel blocking SUPPORTED
            s1, r1 = open_v3_workspace(root / "ws_exec_t6", gpu_slots_db=root / "gpu.db")
            try:
                f_a, f_b = root / "A.txt", root / "B.txt"
                f_a.write_text("42\n", encoding="utf-8")
                f_b.write_text("99\n", encoding="utf-8")
                ing = _ingest_data_files(s1, [f_a, f_b])
                ref_a = ing[0]["ref"]

                # Non-blocking execution: a running long gx_exec MUST NOT hold .gx_out_seal.lock and block a concurrent short gx_exec!
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_a = s1.gx_exec("sleep 1.6 && cat data/A.txt > out/result.txt", inputs={"result.txt": ["data/A.txt"]})
                self.assertTrue(r_a.get("still_running"), r_a)
                t0_conc = _time.perf_counter()
                r_fast = s1.gx_exec("true")
                self.assertEqual(r_fast["returncode"], 0)
                self.assertLess((_time.perf_counter() - t0_conc) * 1000.0, 200.0, "Concurrent gx_exec blocked by lock!")
                s1_re, _ = open_v3_workspace(root / "ws_exec_t6", run_id=r1, gpu_slots_db=root / "gpu.db")
                try:
                    w_a = s1_re.gx_exec(f"wait:{r_a['job_id']}")
                    self.assertEqual(w_a["jobs"][r_a["job_id"]]["status"], "SUCCEEDED")
                    self.assertEqual((s1_re.work_dir / "out" / "result.txt").read_text(encoding="utf-8").strip(), "42")
                    # Identical rewrite reuses existing ref so retraction lineage stays intact
                    r_rw = s1_re.gx_exec("echo 42 > out/result.txt")
                    self.assertEqual(r_rw["sealed_outputs"][0]["reused_existing"], True)
                    ref_rw = r_rw["sealed_outputs"][0]["ref"]
                    # Oversized >64 MiB output stays on disk with warning; rm deletes it cleanly
                    r_big = s1_re.gx_exec("truncate -s 67108865 out/big65m.bin")
                    self.assertEqual(r_big["returncode"], 0)
                    self.assertTrue((s1_re.work_dir / "out" / "big65m.bin").is_file())
                    self.assertTrue(any("67108864" in w for w in (r_big.get("lineage_warnings") or ())), r_big)
                    r_rm = s1_re.gx_exec("rm out/big65m.bin")
                    self.assertEqual(r_rm["returncode"], 0)
                    self.assertFalse((s1_re.work_dir / "out" / "big65m.bin").exists())
                    # Interrupted timeout & cancel outputs MUST NOT support SUPPORTED claims!
                    r_to = s1_re.gx_exec("echo 42 > out/to_out.txt; sleep 20", timeout_seconds=0.4, inputs={"*": ["data/A.txt"]})
                    self.assertTrue(r_to.get("timed_out"), r_to)
                    self.assertFalse(s1_re.gx_publish("Timed-out must block", refs=["out/to_out.txt"], verdict="SUPPORTED")["sealed"])
                    with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                        r_cn = s1_re.gx_exec("echo 42 > out/cn_out.txt; sleep 20", inputs={"*": ["data/A.txt"]})
                    self.assertTrue(r_cn.get("still_running"), r_cn)
                    self.assertEqual(s1_re.gx_exec(f"cancel:{r_cn['job_id']}")["status"], "CANCELLED")
                    self.assertFalse(s1_re.gx_publish("Cancelled must block", refs=["out/cn_out.txt"], verdict="SUPPORTED")["sealed"])
                    # Retracting A blocks out/result.txt and identical rewrite ref!
                    s1_re.retract_source("srcA", ref=ref_a, reason="bad_A")
                    self.assertEqual(resolve_validity(s1_re.store, s1_re.artifacts, [r1], [{"origin_run": r1, "ref": ref_rw}])[0], "RETRACTED")
                    self.assertFalse(s1_re.gx_publish("Retracted A must block", refs=[ref_rw], verdict="SUPPORTED")["sealed"])
                finally:
                    s1_re.close(); s1_re.store.close()
            finally:
                s1.close(); s1.store.close()

            # 2. Managed bg=True $GX_OUT_DIR directory collision prevents partial install & blocks unfinalized ref + 0 orphan .tmp!
            s_col, r_col = open_v3_workspace(root / "ws_col", gpu_slots_db=root / "gpu.db")
            try:
                in_c = s_col.artifacts.seal(r_col, b"42\n", media_type="text/plain").ref
                s_col.record_source("srcC", in_c)
                r_c1 = s_col.gx_exec('sleep 0.6; echo 42 > "$GX_OUT_DIR/aaa"; echo 42 > "$GX_OUT_DIR/collide.txt"', inputs={"*": [in_c]}, bg=True)
                (s_col.work_dir / "out" / "collide.txt").mkdir(parents=True, exist_ok=True)
                w_col = s_col.gx_exec(f"wait:{r_c1['job_id']}")
                self.assertEqual(w_col["jobs"][r_c1["job_id"]]["status"], "SUCCEEDED")
                self.assertFalse((s_col.work_dir / "out" / "aaa").exists(), "Pre-flight must prevent partial install!")
                comp_ref_c = w_col["jobs"][r_c1["job_id"]]["outputs"]["collide.txt"]
                self.assertEqual(resolve_validity(s_col.store, s_col.artifacts, [r_col], [{"origin_run": r_col, "ref": comp_ref_c}])[0], "UNASSESSED")
                self.assertFalse(s_col.gx_publish("Must block unfinalized", refs=[comp_ref_c], verdict="SUPPORTED")["sealed"])
                self.assertEqual(list((s_col.work_dir / "out").glob(".gxtmp.*")), [])
            finally:
                s_col.close(); s_col.store.close()

            # 3. Tier 2 item-cache provenance (truncated origins, self-ref, 2-cycle, stationless fake hits, CANCELLED jsonl, historical watermarks, same-DB replay, cached op_id)
            st_h = root / "st_t6"
            st_h.mkdir()
            p_src = """
import argparse, json, os, sys
from pathlib import Path
sys.path.insert(0, %r)
from _item_cache import compute_item_key, lookup_items, store_items
GX_METHOD_SPEC = {
    "id": "t6-ic@1", "tier": "general", "reusable": True,
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "scores.json"}, {"name": "summary.json"}],
    "parameter_defaults": {"items": "a", "mode": "ok"},
}
ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True, type=Path)
ap.add_argument("--items", default="a")
ap.add_argument("--mode", default="ok")
ap.add_argument("--out", required=True, type=Path)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
names = [x.strip() for x in a.items.split(",") if x.strip()]
k_by = {nm: compute_item_key("t6-ic@1", {"i": nm}) for nm in names}
hits, origins = lookup_items("t6-ic@1", list(k_by.values()))
fresh = {k_by[nm]: {"v": ord(nm[0])} for nm in names if k_by[nm] not in hits}
if a.mode == "cancelled":
    (a.out / "results.jsonl").write_text(json.dumps({"item_id": "c", "status": "CANCELLED"}) + "\\n", encoding="utf-8")
store_items("t6-ic@1", fresh)
(a.out / "scores.json").write_text(json.dumps({nm: hits.get(k_by[nm], {"v": ord(nm[0])})["v"] for nm in names}), encoding="utf-8")
if a.mode == "truncate":
    origins = origins[:1]
elif a.mode == "self":
    self_jid = a.out.resolve().parent.name
    origins = [{"source_kind": "item_cache", "source_db": os.environ["GX_SOURCE_DB"], "source_run": os.environ["GX_SOURCE_RUN"], "source_job": self_jid, "item_keys": sorted(hits.keys()), "n_items": len(hits)}]
elif a.mode == "stationless_fake":
    origins = []
summ = {"status": "SUCCEEDED", "n_failed": 0, "item_cache_hits": (3 if a.mode == "stationless_fake" else len(hits))}
if origins:
    summ["item_cache_origins"] = origins
(a.out / "summary.json").write_text(json.dumps(summ), encoding="utf-8")
""" % (str(_BIO_DIR),)
            ic_py = root / "t6_ic.py"
            ic_py.write_text(p_src, encoding="utf-8")
            d_a, d_b = root / "da.txt", root / "db.txt"
            d_a.write_text("A\n", encoding="utf-8")
            d_b.write_text("B\n", encoding="utf-8")

            cj = root / "results.jsonl"
            cj.write_text(json.dumps({"item_id": "1", "status": "CANCELLED"}) + "\n", encoding="utf-8")
            self.assertTrue(is_partial_output_file("results.jsonl", cj))

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_h), "GX_AUTO_REUSE": "1"}):
                spa, rpa = open_v3_workspace(root / "pa", gpu_slots_db=root / "gpu.db")
                spb, rpb = open_v3_workspace(root / "pb", gpu_slots_db=root / "gpu.db")
                spc, rpc = open_v3_workspace(root / "pc", gpu_slots_db=root / "gpu.db")
                try:
                    ra_in = _ingest_data_files(spa, [d_a])[0]["ref"]
                    rb_in = _ingest_data_files(spb, [d_b])[0]["ref"]
                    rc_in = _ingest_data_files(spc, [d_a])[0]["ref"]
                    spa.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ra_in}], params={"items": "a"})
                    spb.gx_run(str(ic_py), inputs=[{"role": "data", "ref": rb_in}], params={"items": "b"})
                    r_pcanc = spa.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ra_in}], params={"items": "c", "mode": "cancelled"})
                    self.assertEqual(r_pcanc["status"], "SUCCEEDED")
                    r_cc = spc.gx_run(str(ic_py), inputs=[{"role": "data", "ref": rc_in}], params={"items": "c"})
                    self.assertEqual(spc.artifacts.read_json(r_cc["outputs"]["summary.json"], run_id=rpc)["item_cache_hits"], 0)
                    r_tr = spc.gx_run(str(ic_py), inputs=[{"role": "data", "ref": rc_in}], params={"items": "a,b", "mode": "truncate"})
                    self.assertEqual(resolve_validity(spc.store, spc.artifacts, [rpc], [{"origin_run": rpc, "ref": r_tr["outputs"]["scores.json"]}])[0], "UNASSESSED")
                    self.assertFalse(spc.gx_publish("Truncated must block", refs=[r_tr["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])
                    r_sf = spc.gx_run(str(ic_py), inputs=[{"role": "data", "ref": rc_in}], params={"items": "a,b", "mode": "self"})
                    self.assertEqual(resolve_validity(spc.store, spc.artifacts, [rpc], [{"origin_run": rpc, "ref": r_sf["outputs"]["scores.json"]}])[0], "UNASSESSED")
                    self.assertFalse(spc.gx_publish("Self-ref must block", refs=[r_sf["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])
                    cyc_st, _ = resolve_retraction(
                        [{"origin_run": "r", "ref": "a1"}], set(), set(),
                        {("r", "a1"): [{"origin_run": "r", "ref": "a2"}], ("r", "a2"): [{"origin_run": "r", "ref": "a1"}]},
                    )
                    self.assertEqual(cyc_st, "UNASSESSED")
                    # Historical watermarks reproduce VALID cleanly
                    r_ok_c = spc.gx_run(str(ic_py), inputs=[{"role": "data", "ref": rc_in}], params={"items": "a,b"})
                    c_meta = {"source_kind": "item_cache", "source_db": str(spc.store.path.resolve()), "source_run": rpc, "source_job": r_ok_c["job_id"]}
                    st_pre, _, pre_heads = verify_external_origin_live(c_meta)
                    self.assertEqual(st_pre, "VALID")
                    spb.retract_source("srcB", ref=rb_in, reason="bad_B")
                    st_hist, _, ret_heads = verify_external_origin_live(c_meta, external_watermarks=pre_heads)
                    self.assertEqual(st_hist, "VALID")
                    self.assertEqual(ret_heads, pre_heads)
                    # Same-DB cross-run replay preserves RETRACTED
                    rc2 = spa.store.create_run("same-db-consumer")["run_id"]
                    spa_c, _ = open_v3_workspace(root / "pa", run_id=rc2, gpu_slots_db=root / "gpu.db")
                    try:
                        ic2 = _ingest_data_files(spa_c, [d_a])[0]["ref"]
                        r_sc2 = spa_c.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ic2}], params={"items": "a,z"})
                        spa.retract_source("srcA_db", ref=ra_in, reason="same_db_withdraw")
                        wm_e = int(spa.store.conn.execute("SELECT MAX(event_id) AS mx FROM events").fetchone()["mx"])
                        meta_sc2 = {"source_kind": "item_cache", "source_db": str(spa.store.path.resolve()), "source_run": rc2, "source_job": r_sc2["job_id"]}
                        st_r, _, ret_h2 = verify_external_origin_live(meta_sc2, watermark_event_id=wm_e)
                        self.assertEqual(st_r, "RETRACTED")
                        st_rep, _, _ = verify_external_origin_live(meta_sc2, external_watermarks=ret_h2)
                        self.assertEqual(st_rep, "RETRACTED")
                    finally:
                        spa_c.close(); spa_c.store.close()
                    # Cached-response op_id replay works even when GX_AUTO_REUSE=0
                    r_cr1 = spa.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ra_in}], params={"items": "a"}, op_id="cached_op_t6")
                    spa2, _ = open_v3_workspace(root / "pa", run_id=rpa, gpu_slots_db=root / "gpu.db")
                    try:
                        with mock.patch.dict(os.environ, {"GX_AUTO_REUSE": "0"}):
                            r_cr2 = spa2.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ra_in}], params={"items": "a"}, op_id="cached_op_t6")
                            self.assertEqual(r_cr2["outputs"], r_cr1["outputs"])
                            with self.assertRaises(IdempotencyConflict):
                                spa2.gx_run(str(ic_py), inputs=[{"role": "data", "ref": ra_in}], params={"items": "z"}, op_id="cached_op_t6")
                    finally:
                        spa2.close(); spa2.store.close()
                finally:
                    spa.close(); spa.store.close(); spb.close(); spb.store.close(); spc.close(); spc.store.close()

            # Stationless fake hits without origins -> UNASSESSED
            s_ns, r_ns = open_v3_workspace(root / "ws_nostation", gpu_slots_db=root / "gpu.db")
            try:
                in_ns = _ingest_data_files(s_ns, [d_a])[0]["ref"]
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GX_STATION_HOME", None)
                    r_ns_j = s_ns.gx_run(str(ic_py), inputs=[{"role": "data", "ref": in_ns}], params={"items": "x", "mode": "stationless_fake"})
                self.assertEqual(resolve_validity(s_ns.store, s_ns.artifacts, [r_ns], [{"origin_run": r_ns, "ref": r_ns_j["outputs"]["scores.json"]}])[0], "UNASSESSED")
                self.assertFalse(s_ns.gx_publish("Stationless must block", refs=[r_ns_j["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])
            finally:
                s_ns.close(); s_ns.store.close()

            # 4. Tier 2 heldout_seeds integrity (plain script, scalar truncation, seedless, spoof, unbound default, optional-arg pruning, op_id conflict)
            s_ho, r_ho = open_v3_workspace(root / "ws_ho_t6", gpu_slots_db=root / "gpu.db")
            try:
                (s_ho.work_dir / "plain_seed.py").write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--seed', type=int, default=1); ap.add_argument('--out', type=Path, required=True)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'res.json').write_text(json.dumps({'seed': a.seed}))\n",
                    encoding="utf-8",
                )
                (s_ho.work_dir / "plain_noseed.py").write_text("import os\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR'])/'x.txt').write_text('1')\n", encoding="utf-8")
                r_ps7 = s_ho.gx_run("plain_seed.py", params={"heldout_seeds": [7]})
                self.assertEqual(s_ho.artifacts.read_json(r_ps7["outputs"]["res.json"], run_id=r_ho)["seed"], 7)
                with self.assertRaises(SchemaInvalid):
                    s_ho.gx_run("plain_seed.py", params={"heldout_seeds": [7, 8]})
                with self.assertRaises(SchemaInvalid):
                    s_ho.gx_run("plain_noseed.py", params={"heldout_seeds": [7]})
                reg_ho = root / "reg_ho.py"
                reg_ho.write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "GX_METHOD_SPEC = {'id': 'reg-ho@1', 'tier': 'general', 'reusable': True, 'outputs': [{'name': 'out.json'}], 'parameter_defaults': {'seed': 1}}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--seed', type=int, default=1); ap.add_argument('--out', type=Path, required=True)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'out.json').write_text(json.dumps({'seed': a.seed}))\n",
                    encoding="utf-8",
                )
                s_ho.gx_run(str(reg_ho), params={"heldout_seeds": [7]})
                r_ord = s_ho.gx_run(str(reg_ho), params={"seed": 7}, ops={"reuse": True}, op_id="ho_conflict_op")
                self.assertFalse(r_ord.get("reused"), r_ord)
                with self.assertRaises(IdempotencyConflict):
                    s_ho.gx_run(str(reg_ho), params={"heldout_seeds": [7]}, op_id="ho_conflict_op")
                req_ref = s_ho.artifacts.seal(r_ho, b'{"seed": 1, "modelSeeds": [1]}\n', media_type="application/json").ref
                cfg_ref = s_ho.artifacts.seal(r_ho, b"cfg\n", media_type="text/plain").ref
                (s_ho.work_dir / "af3-fold.py").write_text("import argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--request', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'r.json').write_text(a.request.read_text())\n", encoding="utf-8")
                (s_ho.work_dir / "spoof.py").write_text("GX_METHOD_SPEC={'id':'af3-fold@3','inputs':[{'role':'request','required':True}],'outputs':[{'name':'r.json'}]}\nimport argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--request', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'r.json').write_text(a.request.read_text())\n", encoding="utf-8")
                (s_ho.work_dir / "unbound_seed.py").write_text("GX_METHOD_SPEC={'id':'unbound-s@1','inputs':[{'role':'request','required':True}],'outputs':[{'name':'r.json'}],'parameter_defaults':{'seeds':'1'},'args':['--request','{in.request}','--out','{out.dir}']}\nimport argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--request', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'r.json').write_text(a.request.read_text())\n", encoding="utf-8")
                (s_ho.work_dir / "unbound_tpl.py").write_text("GX_METHOD_SPEC={'id':'unbound-t@1','inputs':[{'role':'request','required':True}],'outputs':[{'name':'r.json'}],'parameter_defaults':{'seeds':'1'},'argv_template':['{env.python}','-B','{entry_script}','--request','{in.request}','--out','{out.dir}']}\nimport argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--request', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'r.json').write_text(a.request.read_text())\n", encoding="utf-8")
                (s_ho.work_dir / "opt_seed.py").write_text(
                    "GX_METHOD_SPEC = {'id': 'opt-seed@1', 'inputs': [{'role': 'request', 'required': True}, {'role': 'config', 'required': False}], 'outputs': [{'name': 'out.json'}], 'parameter_defaults': {'seeds': '1'}, 'args': ['--request', '{in.request}', '--sampler={in.config?}:seeds={param.seeds}', '--out', '{out.dir}']}\n"
                    "import argparse, json\nfrom pathlib import Path\nap = argparse.ArgumentParser(); ap.add_argument('--request', type=Path, required=True); ap.add_argument('--sampler', default='none:seeds=1'); ap.add_argument('--out', type=Path, required=True)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'out.json').write_text(json.dumps({'sampler': a.sampler}))\n",
                    encoding="utf-8",
                )
                for sc_nm in ("af3-fold.py", "spoof.py", "unbound_seed.py", "unbound_tpl.py", "opt_seed.py"):
                    for ho_s in ([7], [7, 8]):
                        with self.assertRaises(SchemaInvalid):
                            s_ho.gx_run(sc_nm, inputs=[{"role": "request", "ref": req_ref}], params={"heldout_seeds": ho_s})
                for ho_s, want_s in (([7], "7"), ([7, 8], "7,8")):
                    r_opt = s_ho.gx_run("opt_seed.py", inputs=[{"role": "request", "ref": req_ref}, {"role": "config", "ref": cfg_ref}], params={"heldout_seeds": ho_s})
                    self.assertEqual(r_opt["status"], "SUCCEEDED", r_opt)
                    self.assertTrue(s_ho.artifacts.read_json(r_opt["outputs"]["out.json"], run_id=r_ho)["sampler"].endswith(f":seeds={want_s}"))
            finally:
                s_ho.close(); s_ho.store.close()

    def test_07_codex_r1_trust_boundary_closures(self) -> None:
        """Reproduces and proves closure of all Codex R1 Trust-Boundary findings (P0-01..P0-08, P1-01..P1-04, P2)."""
        import signal as _signal
        import threading as _threading
        import time as _time
        from gx_core.errors import SchemaInvalid
        from gx_core.v3 import evidence as v3_ev

        with tempfile.TemporaryDirectory(prefix="gx_v39_r1fix_") as td:
            root = Path(td)

            # 1. P0-01 (unrelated sleeper must NOT steal promoted shell out/a) + P0-02 (premature publish before cancel stays blocked) + P0-03 (killed worker missing .rc -> OUTCOME_UNKNOWN, not SUCCEEDED!)
            s1, r1 = open_v3_workspace(root / "ws_p0123", gpu_slots_db=root / "gpu.db")
            try:
                in_a = s1.artifacts.seal(r1, b"42\n", media_type="text/plain").ref
                s1.record_source("srcA", in_a)
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_p1 = s1.gx_exec("sleep 1.2 && echo 42 > out/a && sleep 1.5", inputs={"a": [in_a]})
                self.assertTrue(r_p1.get("still_running"), r_p1)
                r_slp = s1.gx_exec("sleep 0.65")
                self.assertEqual(r_slp["sealed_outputs"], [], f"Unrelated sleeper stole out/a: {r_slp}")
                # P0-02: Premature publish while promoted shell still running MUST block and stay blocked after cancel!
                early_ref = s1._resolve_or_seal_ref("out/a", seat_id="lead")
                self.assertFalse(s1.gx_publish("Premature publish must block", refs=["out/a"], verdict="SUPPORTED")["sealed"])
                self.assertEqual(s1.gx_exec(f"cancel:{r_p1['job_id']}")["status"], "CANCELLED")
                self.assertFalse(s1.gx_publish("Early ref must remain blocked after cancel", refs=[early_ref], verdict="SUPPORTED")["sealed"])
                self.assertFalse(s1.gx_publish("Cancelled out/a must block", refs=["out/a"], verdict="SUPPORTED")["sealed"])

                # P0-03: Externally SIGKILLed promoted worker without .rc on reopened session MUST NOT invent rc=0!
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_k = s1.gx_exec("echo partial > out/killed.txt && sleep 20", inputs={"*": [in_a]})
                self.assertTrue(r_k.get("still_running"), r_k)
                from gx_core.v3.session import _LOCAL_EXEC_PROCS
                st_p = s1.work_dir / ".gx_exec_jobs" / f"{r_k['job_id']}.json"
                st_d = json.loads(st_p.read_text(encoding="utf-8"))
                os.killpg(int(st_d["pid"]), _signal.SIGKILL)
                if (lp := _LOCAL_EXEC_PROCS.pop(r_k["job_id"], None)) is not None:
                    lp.wait(timeout=3.0)
                s1_re, _ = open_v3_workspace(root / "ws_p0123", run_id=r1, gpu_slots_db=root / "gpu.db")
                try:
                    w_k = s1_re.gx_exec(f"wait:{r_k['job_id']}")
                    self.assertEqual(w_k["jobs"][r_k["job_id"]]["status"], "OUTCOME_UNKNOWN", w_k)
                    self.assertFalse(s1_re.gx_publish("Killed worker output must block", refs=["out/killed.txt"], verdict="SUPPORTED")["sealed"])
                finally:
                    s1_re.close(); s1_re.store.close()
            finally:
                s1.close(); s1.store.close()

            # 2. P1-01 (concurrent reopened waiters -> 1 exec.completed, no wiped outputs; cancel after finished keeps SUCCEEDED) + P1-02 (disjoint input locks run in parallel!)
            s2, r2 = open_v3_workspace(root / "ws_p112", gpu_slots_db=root / "gpu.db")
            try:
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_w = s2.gx_exec("sleep 1.2 && echo ok > out/done.txt")
                self.assertTrue(r_w.get("still_running"))
                _time.sleep(0.5)
                res_w: list[dict] = []
                def _waiter() -> None:
                    sw, _ = open_v3_workspace(root / "ws_p112", run_id=r2, gpu_slots_db=root / "gpu.db")
                    try:
                        res_w.append(sw.gx_exec(f"wait:{r_w['job_id']}"))
                    finally:
                        sw.close(); sw.store.close()
                t1, t2 = _threading.Thread(target=_waiter), _threading.Thread(target=_waiter)
                t1.start(); t2.start(); t1.join(); t2.join()
                n_ec = s2.store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=?", (r2, r_w["job_id"])).fetchone()[0]
                self.assertEqual(n_ec, 1)
                self.assertTrue(all("done.txt" in x["jobs"][r_w["job_id"]]["outputs"] for x in res_w), res_w)
                # Cancel after finished unpolled shell must preserve SUCCEEDED
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_fin = s2.gx_exec("sleep 1.15 && echo fin > out/fin.txt")
                self.assertTrue(r_fin.get("still_running"))
                _time.sleep(0.45)
                c_fin = s2.gx_exec(f"cancel:{r_fin['job_id']}")
                self.assertEqual(c_fin["status"], "SUCCEEDED", c_fin)
                # P1-02: Disjoint declared inputs run in parallel without blocking behind 0.7s sleeper!
                in1 = s2.artifacts.seal(r2, b"1", media_type="text/plain").ref
                in2 = s2.artifacts.seal(r2, b"2", media_type="text/plain").ref
                bg_err: list[Exception] = []
                def _slow_in() -> None:
                    try:
                        s2.gx_exec("sleep 0.7 && echo 1 > out/x.txt", inputs={"x.txt": [in1]})
                    except Exception as exc:
                        bg_err.append(exc)
                ts = _threading.Thread(target=_slow_in)
                ts.start()
                _time.sleep(0.1)
                t0_d = _time.perf_counter()
                r_disj = s2.gx_exec("echo 2 > out/y.txt", inputs={"y.txt": [in2]})
                dt_disj_ms = (_time.perf_counter() - t0_d) * 1000.0
                ts.join()
                self.assertEqual(bg_err, [])
                self.assertEqual(r_disj["returncode"], 0)
                self.assertLess(dt_disj_ms, 350.0, f"Disjoint inputs serialized: {dt_disj_ms:.1f} ms")
            finally:
                s2.close(); s2.store.close()

            # 3. P0-04 (PARTIAL summary blocks SUPPORTED) + P0-08 (disagreeing top-level vs gx_metrics item_cache_hits -> corrupt) + P0-07 (callable heldout_seeds rejected) + P1-03 (inferred plain --seeds gets CSV '7,8') + P2 (single verify on sniff)
            s3, r3 = open_v3_workspace(root / "ws_p0478", gpu_slots_db=root / "gpu.db")
            try:
                self.assertEqual(v3_ev.validate_item_cache_origins({"item_cache_hits": 0, "gx_metrics": {"item_cache_hits": 2}})[0], "corrupt")
                (s3.work_dir / "part_job.py").write_text(
                    "import json, os\nfrom pathlib import Path\n"
                    "od = Path(os.environ['GX_OUT_DIR'])\n"
                    "(od / 'scores.json').write_text(json.dumps({'x': 1}))\n"
                    "(od / 'summary.json').write_text(json.dumps({'status': 'PARTIAL', 'n_failed': 1}))\n",
                    encoding="utf-8",
                )
                rp = s3.gx_run("part_job.py")
                self.assertEqual(rp["status"], "SUCCEEDED")
                self.assertEqual(v3_ev.resolve_validity(s3.store, s3.artifacts, [r3], [{"origin_run": r3, "ref": rp["outputs"]["scores.json"]}])[0], "UNASSESSED")
                self.assertFalse(s3.gx_publish("Partial job must not seal SUPPORTED", refs=[rp["outputs"]["scores.json"]], verdict="SUPPORTED")["sealed"])
                # P0-07: Registered callable rejects heldout_seeds and overlapping search_seeds!
                s3.catalog.add_tool("demo_fn", lambda **_kw: {"ok": True})
                for bad_p in ({"heldout_seeds": [7], "search_seeds": [7]}, {"heldout_seeds": [7]}):
                    with self.assertRaises(SchemaInvalid):
                        s3.gx_run("demo_fn", params=bad_p)
                # P1-03: Inferred plain-script --seeds receives CSV '7,8', not '[7, 8]'!
                (s3.work_dir / "csv_seeds.py").write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--seeds', default='1'); ap.add_argument('--out', type=Path, required=True)\n"
                    "a = ap.parse_args(); vals = [int(x) for x in a.seeds.split(',')]; a.out.mkdir(parents=True, exist_ok=True)\n"
                    "(a.out / 'res.json').write_text(json.dumps({'seeds': vals}))\n",
                    encoding="utf-8",
                )
                r_cs = s3.gx_run("csv_seeds.py", params={"heldout_seeds": [7, 8]})
                self.assertEqual(r_cs["status"], "SUCCEEDED", r_cs)
                self.assertEqual(s3.artifacts.read_json(r_cs["outputs"]["res.json"], run_id=r3)["seeds"], [7, 8])
                # P2: Header sniff in catalog.py calls artifacts.verify() ONLY ONCE (not twice!)
                art_p2 = s3.artifacts.seal(r3, b'{"k": 1}\n', media_type="application/octet-stream")
                (s3.work_dir / "sn_in.py").write_text("import argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--data', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n", encoding="utf-8")
                sp_p2 = s3.catalog.resolve_method("sn_in.py", work_dir=s3.work_dir, input_roles=["data"])
                assert sp_p2 is not None
                orig_ver = s3.artifacts.verify
                v_calls = {"n": 0}
                def _cnt_ver(ref_v, *, run_id=None):
                    if ref_v == art_p2.ref:
                        v_calls["n"] += 1
                    return orig_ver(ref_v, run_id=run_id)
                with mock.patch.object(s3.artifacts, "verify", _cnt_ver):
                    bc_p2 = sp_p2.to_bound_call(run_id=r3, op_id="op_p2", edges=[{"role": "data", "ref": art_p2.ref}], params=None, ops=None, artifacts=s3.artifacts, store=s3.store, budget_ref=s3.budget_ref, work_dir=s3.work_dir)
                self.assertEqual(bc_p2.inputs[0].output, "data.json")
                self.assertEqual(v_calls["n"], 1, f"Expected 1 verify call, got {v_calls['n']}")
            finally:
                s3.close(); s3.store.close()

            # 4. P0-05 (deleted producer input blob invalidates local & external item cache) + P0-06 (same-DB A->B ancestor retraction caught before external C commit!)
            st_r1 = root / "st_p056"
            st_r1.mkdir()
            m_py = root / "p056_ic.py"
            m_py.write_text(
                f"import argparse, json, sys\nfrom pathlib import Path\nsys.path.insert(0, {str(_BIO_DIR)!r})\n"
                "from _item_cache import compute_item_key, lookup_items, store_items\n"
                "GX_METHOD_SPEC = {'id': 'p056-ic@1', 'tier': 'general', 'reusable': True, 'inputs': [{'role': 'data', 'required': True}], 'outputs': [{'name': 'scores.json'}, {'name': 'summary.json'}], 'parameter_defaults': {'items': 'a'}}\n"
                "ap = argparse.ArgumentParser(); ap.add_argument('--data', required=True, type=Path); ap.add_argument('--items', default='a'); ap.add_argument('--out', required=True, type=Path)\n"
                "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                "names = [x.strip() for x in a.items.split(',') if x.strip()]\n"
                "k_by = {nm: compute_item_key('p056-ic@1', {'i': nm}) for nm in names}\n"
                "hits, origins = lookup_items('p056-ic@1', list(k_by.values()))\n"
                "store_items('p056-ic@1', {k_by[nm]: {'v': ord(nm[0])} for nm in names if k_by[nm] not in hits})\n"
                "(a.out/'scores.json').write_text(json.dumps({nm: hits.get(k_by[nm], {'v': ord(nm[0])})['v'] for nm in names}))\n"
                "(a.out/'summary.json').write_text(json.dumps({'status': 'SUCCEEDED', 'n_failed': 0, 'item_cache_hits': len(hits), **({'item_cache_origins': origins} if origins else {})}))\n",
                encoding="utf-8",
            )
            df_ab = root / "ab.txt"
            df_ab.write_text("AB\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_r1), "GX_AUTO_REUSE": "1"}):
                sa, ra = open_v3_workspace(root / "proj_ab", gpu_slots_db=root / "gpu.db")
                rb = sa.store.create_run("run-b")["run_id"]
                sb, _ = open_v3_workspace(root / "proj_ab", run_id=rb, gpu_slots_db=root / "gpu.db")
                sc, rc = open_v3_workspace(root / "proj_c", gpu_slots_db=root / "gpu.db")
                try:
                    ia = _ingest_data_files(sa, [df_ab])[0]["ref"]
                    ib = _ingest_data_files(sb, [df_ab])[0]["ref"]
                    ic = _ingest_data_files(sc, [df_ab])[0]["ref"]
                    sa.gx_run(str(m_py), inputs=[{"role": "data", "ref": ia}], params={"items": "a"})
                    sb.gx_run(str(m_py), inputs=[{"role": "data", "ref": ib}], params={"items": "a,b"})
                    r_c = sc.gx_run(str(m_py), inputs=[{"role": "data", "ref": ic}], params={"items": "b"})
                    out_c = r_c["outputs"]["scores.json"]
                    # P0-06: Retract A right before C's commit check -> MUST detect ancestor head change and BLOCK!
                    orig_chk = v3_ev.has_concurrent_evidence_change
                    retracted_once = {"done": False}
                    def _race_retract(st_arg, heads_arg):
                        if not retracted_once["done"]:
                            retracted_once["done"] = True
                            sa.retract_source("srcAB", ref=ia, reason="late_race_retract")
                        return orig_chk(st_arg, heads_arg)
                    with mock.patch.object(v3_ev, "has_concurrent_evidence_change", _race_retract):
                        pub_race = sc.gx_publish("Race publish must block", refs=[out_c], verdict="SUPPORTED")
                    self.assertFalse(pub_race["sealed"], pub_race)
                finally:
                    sa.close(); sa.store.close(); sb.close(); sb.store.close(); sc.close(); sc.store.close()

            # P0-05: Deleting producer input CAS blob invalidates item-cache reuse & blocks SUPPORTED!
            st_p5 = root / "st_p05"
            st_p5.mkdir()
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_p5), "GX_AUTO_REUSE": "1"}):
                sp1, rp1 = open_v3_workspace(root / "p5_1", gpu_slots_db=root / "gpu.db")
                sp2, rp2 = open_v3_workspace(root / "p5_2", gpu_slots_db=root / "gpu.db")
                try:
                    in1 = _ingest_data_files(sp1, [df_ab])[0]["ref"]
                    in2 = _ingest_data_files(sp2, [df_ab])[0]["ref"]
                    sp1.gx_run(str(m_py), inputs=[{"role": "data", "ref": in1}], params={"items": "q"})
                    sp1.artifacts.blob_path(in1, run_id=rp1).unlink()
                    r_p2 = sp2.gx_run(str(m_py), inputs=[{"role": "data", "ref": in2}], params={"items": "q"})
                    self.assertEqual(sp2.artifacts.read_json(r_p2["outputs"]["summary.json"], run_id=rp2)["item_cache_hits"], 0)
                finally:
                    sp1.close(); sp1.store.close(); sp2.close(); sp2.store.close()

            # 5. P1-04: Duplicate non-batch variant IDs in bio_physics_energy MUST NOT collapse or drop a failed row!
            import bio_physics_energy as bpe
            pdb_dup = root / "dup.pdb"
            pdb_dup.write_text("ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00 20.00           C\nEND\n", encoding="utf-8")
            v_dup = root / "dup_vars.csv"
            v_dup.write_text("variant_id,mutations\nV1,A:A1G\nV1,A:A1V\n", encoding="utf-8")
            out_dup = root / "out_dup"
            out_dup.mkdir()
            def _fake_worker(task: dict) -> dict:
                if task["pts"] and task["pts"][0]["mut"] == "G":
                    return {"variant_id": task["variant_id"], "status": "FAILED", "n_mutations": 1, "error": "mock_fail"}
                return {"variant_id": task["variant_id"], "status": "SUCCEEDED", "n_mutations": len(task["pts"]), "total_score": -10.0, "dg_separated": -5.0, "dsasa": 100.0, "delta_unsat_hbonds": 0.0}
            ns_dup = argparse.Namespace(structure=pdb_dup, variants=v_dup, variant_list="", batch=None, protocol="pyrosetta_ddg", partner_chains="A", repack_radius=8.0, replicates=1, workers=1, seed=42, out=out_dup)
            with mock.patch.dict(os.environ, {"GX_ITEM_CACHE": "0"}), mock.patch.object(bpe, "_eval_pyrosetta_worker", _fake_worker):
                summ_dup = bpe._run_pyrosetta_protocol(ns_dup)
            self.assertEqual(summ_dup["status"], "PARTIAL", summ_dup)
            self.assertEqual(summ_dup["n_failed"], 1, summ_dup)

            # 6. Round 2 exact 4 residual closures: (a) P0-01 reverse order, (b) P0-02 gx_run on unfinalized out/, (c) P0-03 locally tracked SIGKILL, (d) P1-02 concurrent disjoint commands keep distinct ancestry!
            s_r2, r_r2 = open_v3_workspace(root / "ws_r2_four", gpu_slots_db=root / "gpu.db")
            try:
                raw_ref = s_r2.artifacts.seal(r_r2, b"42\n", media_type="text/plain").ref
                in_x = s_r2.artifacts.seal(r_r2, b"X\n", media_type="text/plain").ref
                in_y = s_r2.artifacts.seal(r_r2, b"Y\n", media_type="text/plain").ref
                s_r2.record_source("raw_r2", raw_ref)
                s_r2.record_source("src_x", in_x)
                s_r2.record_source("src_y", in_y)
                # (a) P0-01 reverse order: promoted sleeper + writer with inputs={"b": [raw_ref]} -> writer seals b with raw_ref, sleeper does NOT overwrite!
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_slp2 = s_r2.gx_exec("sleep 1.55")
                self.assertTrue(r_slp2.get("still_running"))
                r_wr = s_r2.gx_exec("echo 42 > out/b", inputs={"b": [raw_ref]})
                self.assertEqual(len(r_wr["sealed_outputs"]), 1, r_wr)
                s_r2.gx_exec(f"wait:{r_slp2['job_id']}")
                s_r2.retract_source("raw_r2", ref=raw_ref, reason="bad_raw")
                self.assertFalse(s_r2.gx_publish("Reverse order b must block", refs=["out/b"], verdict="SUPPORTED")["sealed"])

                # (b) P0-02: gx_run attempting to consume unfinalized out/prod.txt while promoted producer runs MUST raise SchemaInvalid!
                (s_r2.work_dir / "dbl.py").write_text("import argparse\nfrom pathlib import Path\nap=argparse.ArgumentParser(); ap.add_argument('--data', type=Path, required=True); ap.add_argument('--out', type=Path, required=True); a=ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True); (a.out/'res.txt').write_text(str(int(a.data.read_text().strip())*2))\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_prod2 = s_r2.gx_exec("echo 42 > out/prod.txt && sleep 20", inputs={"prod.txt": [in_x]})
                self.assertTrue(r_prod2.get("still_running"))
                with self.assertRaises(SchemaInvalid):
                    s_r2.gx_run("dbl.py", inputs=[{"role": "data", "path": "out/prod.txt"}])
                s_r2.gx_exec(f"cancel:{r_prod2['job_id']}")

                # (c) P0-03: Locally tracked promoted worker SIGKILLed before .rc -> OUTCOME_UNKNOWN & blocks SUPPORTED!
                with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                    r_kl = s_r2.gx_exec("echo 42 > out/kl.txt && sleep 20", inputs={"kl.txt": [in_y]})
                self.assertTrue(r_kl.get("still_running"))
                st_kl = json.loads((s_r2.work_dir / ".gx_exec_jobs" / f"{r_kl['job_id']}.json").read_text(encoding="utf-8"))
                os.killpg(int(st_kl["pid"]), _signal.SIGKILL)
                _time.sleep(0.15)
                w_kl = s_r2.gx_exec(f"wait:{r_kl['job_id']}")
                self.assertEqual(w_kl["jobs"][r_kl["job_id"]]["status"], "OUTCOME_UNKNOWN", w_kl)
                self.assertFalse(s_r2.gx_publish("Locally tracked killed worker must block", refs=["out/kl.txt"], verdict="SUPPORTED")["sealed"])

                # (d) P1-02: Concurrent disjoint commands writing out/cx and out/cy keep exact separate ancestry!
                err_cx: list[Exception] = []
                def _w_cx() -> None:
                    try:
                        s_r2.gx_exec("echo X > out/cx && sleep 0.6", inputs={"cx": [in_x]})
                    except Exception as exc:
                        err_cx.append(exc)
                tcx = _threading.Thread(target=_w_cx)
                tcx.start()
                _time.sleep(0.15)
                r_cy = s_r2.gx_exec("echo Y > out/cy", inputs={"cy": [in_y]})
                tcx.join()
                self.assertEqual(err_cx, [])
                self.assertEqual([o["path"] for o in r_cy["sealed_outputs"]], ["out/cy"], r_cy)
                s_r2.retract_source("src_x", ref=in_x, reason="bad_x")
                self.assertFalse(s_r2.gx_publish("Concurrent cx must inherit in_x retraction", refs=["out/cx"], verdict="SUPPORTED")["sealed"])
                self.assertTrue(s_r2.gx_publish("Disjoint cy must remain VALID", refs=["out/cy"], verdict="SUPPORTED")["sealed"])
            finally:
                s_r2.close(); s_r2.store.close()


if __name__ == "__main__":
    unittest.main()
