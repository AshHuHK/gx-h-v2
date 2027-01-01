"""Warm GPU model handler for bio-score-variants@1 (ESM-2 650M/3B bf16 + LigandMPNN/ProteinMPNN).

Runs inside reclaimable HotWeightsServer so repeated & partial-miss scoring calls across runs/projects
skip ~35s checkpoint reloads and reuse WT chain log-probs + GPU backbone encoder embeddings.
"""
from __future__ import annotations

import gc
import hashlib
import os
from pathlib import Path
import sys
from typing import Any, Mapping


def _bio_methods_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "methods" / "bio"


def _import_bio_scorer() -> Any:
    bdir = str(_bio_methods_dir())
    if bdir not in sys.path:
        sys.path.insert(0, bdir)
    import bio_score_variants as bsv  # type: ignore
    return bsv


class BioScorerHotHandler:
    """Warm GPU weights-only handler (ZERO cross-job user data caches -> airtight R15 & GX_ITEM_CACHE=0)."""

    def __init__(self) -> None:
        import torch
        self._torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.esm_pool: dict[tuple[str, bool], tuple[str, Any, Any]] = {}
        self.mpnn_pool: dict[tuple[str, str], tuple[str, Any, int]] = {}
        self._hroot = Path(__file__).resolve().parents[3]
        self._bsv = _import_bio_scorer()
        # Freeze code fingerprint ONCE at daemon init so on-disk edits can NEVER spoof loaded Python code!
        self._code_sha = str(self._bsv._scorer_code_fingerprint(self._hroot))

    def fingerprint(self) -> str:
        return self._code_sha

    def _bound_cache(self, cache: dict[Any, Any], max_items: int) -> None:
        while len(cache) > max_items:
            cache.pop(next(iter(cache)), None)

    def _ensure_esm(self, *, model_name: str, ckpt_path: Path, weight_fp_key: str, use_low_prec: bool) -> tuple[Any, Any, bool]:
        torch = self._torch
        loaded_now = False
        pkey = (model_name, bool(use_low_prec))
        if pkey in self.esm_pool and self.esm_pool[pkey][0] != weight_fp_key:
            self.esm_pool.pop(pkey, None)
            gc.collect()
            if self.device == "cuda":
                torch.cuda.empty_cache()
        if pkey not in self.esm_pool:
            if self.esm_pool and self.device == "cuda" and (model_name == "esm2_3b" or any(k[0] == "esm2_3b" for k in self.esm_pool)):
                try:
                    if torch.cuda.mem_get_info()[0] < 14 * 1024**3:
                        self.esm_pool.clear()
                        gc.collect()
                        torch.cuda.empty_cache()
                except Exception:
                    pass
            m, alp = self._bsv._load_esm2_model(ckpt_path, self.device, use_low_prec=use_low_prec)
            self.esm_pool[pkey] = (weight_fp_key, m, alp)
            loaded_now = True
        _fp, m, alp = self.esm_pool[pkey]
        return m, alp, loaded_now

    def _ensure_mpnn(self, *, model_type: str, mpnn_dir: Path, ckpt_path: Path, ckpt_sha: str, weight_fp_key: str) -> tuple[Any, int, bool]:
        torch = self._torch
        loaded_now = False
        pool_key = (model_type, ckpt_sha or str(ckpt_path.resolve()))
        if pool_key in self.mpnn_pool and self.mpnn_pool[pool_key][0] != ckpt_sha:
            self.mpnn_pool.pop(pool_key, None)
            gc.collect()
            if self.device == "cuda":
                torch.cuda.empty_cache()
        if pool_key not in self.mpnn_pool:
            self._bound_cache(self.mpnn_pool, 7)
            from _mpnn_gemmi import load_mpnn_model  # type: ignore
            mm, actx = load_mpnn_model(mpnn_dir, ckpt_path, model_type=model_type, device=self.device)
            self.mpnn_pool[pool_key] = (ckpt_sha or weight_fp_key, mm, actx)
            loaded_now = True
        _fp, mm, actx = self.mpnn_pool[pool_key]
        return mm, actx, loaded_now

    def __call__(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        bsv = getattr(self, "_bsv", None) or _import_bio_scorer()
        frozen_sha = getattr(self, "_code_sha", None)
        req_code_sha = payload.get("scorer_code_sha")
        if req_code_sha is not None and frozen_sha is not None and str(req_code_sha) != frozen_sha:
            raise ValueError(f"scorer_code_sha mismatch: requested {req_code_sha!r}, daemon frozen at {frozen_sha!r}")
        op = str(payload.get("op") or "").strip().lower()
        if op in ("esm2", "esm2_masked"):
            torch = self._torch
            model_name = str(payload["model"])
            ckpt_path = Path(str(payload["ckpt_path"]))
            weight_fp_key = str(payload["weight_fp_key"])
            use_low_prec = bool(payload.get("use_low_prec", model_name == "esm2_3b"))
            actual_prec = f"{self.device}:{'bf16' if (use_low_prec and self.device == 'cuda' and torch.cuda.is_bf16_supported()) else ('fp16' if (use_low_prec and self.device == 'cuda') else 'fp32')}"
            req_prec = payload.get("device_prec")
            if req_prec is not None and str(req_prec) != actual_prec:
                raise ValueError(f"device_prec mismatch: requested {req_prec!r}, daemon runs {actual_prec!r}")
            chains = dict(payload["chains"])
            variants = [(str(v[0]), list(v[1])) for v in payload["variants"]]
            m, alp, loaded_now = self._ensure_esm(
                model_name=model_name, ckpt_path=ckpt_path, weight_fp_key=weight_fp_key, use_low_prec=use_low_prec
            )
            # Call-scoped intermediate cache ONLY (never leaks across jobs/R15 boundaries!)
            if op == "esm2_masked":
                scores = bsv._score_esm2_masked_loaded(
                    m, alp, chains, variants, self.device,
                    masked_lp_cache={}, is_large_model=(model_name == "esm2_3b"),
                )
            else:
                scores = bsv._score_esm2_loaded(m, alp, chains, variants, self.device, lp_cache={})
            return {
                "scores": scores,
                "ckpt_loaded": loaded_now,
                "device": self.device,
                "device_prec": actual_prec,
                **({"scorer_code_sha": frozen_sha} if frozen_sha else {}),
                "pid": os.getpid(),
            }

        if op in ("mpnn_binding", "mpnn_keep"):
            model_type = str(payload["model_type"])
            mpnn_mode = str(payload.get("mpnn_mode") or "legacy_full").strip().lower()
            mpnn_dir = Path(str(payload["mpnn_dir"]))
            ckpt_path = Path(str(payload["ckpt_path"]))
            weight_fp_key = str(payload["weight_fp_key"])
            ckpt_sha = str(payload.get("ckpt_sha256") or "")
            structure = Path(str(payload["structure_path"]))
            expected_sha = str(payload["structure_sha256"])
            if not structure.is_file():
                raise FileNotFoundError(f"structure file not found: {structure}")
            actual_sha = hashlib.sha256(structure.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(f"structure sha256 mismatch: expected {expected_sha}, got {actual_sha}")
            variants = [(str(v[0]), list(v[1])) for v in payload["variants"]]
            num_orders = int(payload["num_orders"])
            seed = int(payload["seed"])
            mm, actx, loaded_now = self._ensure_mpnn(
                model_type=model_type, mpnn_dir=mpnn_dir, ckpt_path=ckpt_path,
                ckpt_sha=ckpt_sha, weight_fp_key=weight_fp_key,
            )
            # Call-scoped encoder cache ONLY (zero cross-job user data in daemon RAM!)
            call_ecache: dict[Any, Any] = {}
            score_fn = bsv._score_ligandmpnn_matched_loaded if mpnn_mode == "matched_fast" else bsv._score_ligandmpnn_loaded
            extra_kw = {"ckpt_key": ckpt_sha or weight_fp_key} if mpnn_mode == "matched_fast" else {}
            if op == "mpnn_binding":
                g1 = [str(c) for c in payload["g1"]]
                g2 = [str(c) for c in payload["g2"]]
                both = g1 + [c for c in g2 if c not in g1]
                c_sc = score_fn(
                    mm, actx, structure, both, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=call_ecache, allow_other_chains=False, **extra_kw,
                )
                m1_sc = score_fn(
                    mm, actx, structure, g1, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=call_ecache, allow_other_chains=True, **extra_kw,
                )
                m2_sc = score_fn(
                    mm, actx, structure, g2, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=call_ecache, allow_other_chains=True, **extra_kw,
                )
                m_sc = {vid: round(m1_sc[vid] + m2_sc[vid], 5) for vid, _ in variants}
                b_sc = {vid: round(c_sc[vid] - m_sc[vid], 5) for vid, _ in variants}
                return {
                    "complex_dnll": c_sc,
                    "monomer_dnll": m_sc,
                    "bind_ddnll": b_sc,
                    "ckpt_loaded": loaded_now,
                    "device": self.device,
                    "mpnn_mode": mpnn_mode,
                    **({"scorer_code_sha": frozen_sha} if frozen_sha else {}),
                    "pid": os.getpid(),
                }
            keep = [str(c) for c in payload["keep"]]
            d_sc = score_fn(
                mm, actx, structure, keep, variants,
                model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                enc_cache=call_ecache, allow_other_chains=False, **extra_kw,
            )
            return {
                "dnll": d_sc,
                "ckpt_loaded": loaded_now,
                "device": self.device,
                "mpnn_mode": mpnn_mode,
                **({"scorer_code_sha": frozen_sha} if frozen_sha else {}),
                "pid": os.getpid(),
            }

        raise ValueError(f"unsupported bio scorer hot op: {op!r}")

    def unload(self) -> None:
        torch = self._torch
        self.esm_pool.clear()
        self.mpnn_pool.clear()
        gc.collect()
        if self.device == "cuda" and torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()


def current_bio_scorer_fingerprint() -> str:
    hroot = Path(__file__).resolve().parents[3]
    return str(_import_bio_scorer()._scorer_code_fingerprint(hroot))


def create_bio_scorer_handler() -> BioScorerHotHandler:
    return BioScorerHotHandler()
