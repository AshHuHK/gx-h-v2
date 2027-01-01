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
    """Lazy-loading, bounded-cache warm GPU handler sharing exact scoring math with bio_score_variants.py."""

    def __init__(self) -> None:
        import torch
        self._torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.esm_pool: dict[str, tuple[str, Any, Any, dict[str, Any]]] = {}
        self.mpnn_pool: dict[str, tuple[str, Any, int, dict[tuple[str, tuple[str, ...], str], dict[str, Any]]]] = {}

    def _bound_cache(self, cache: dict[Any, Any], max_items: int) -> None:
        while len(cache) > max_items:
            cache.pop(next(iter(cache)), None)

    def _ensure_esm(self, bsv: Any, *, model_name: str, ckpt_path: Path, weight_fp_key: str, use_low_prec: bool) -> tuple[Any, Any, dict[str, Any], bool]:
        torch = self._torch
        loaded_now = False
        if model_name in self.esm_pool and self.esm_pool[model_name][0] != weight_fp_key:
            self.esm_pool.pop(model_name, None)
            gc.collect()
            if self.device == "cuda":
                torch.cuda.empty_cache()
        if model_name not in self.esm_pool:
            if self.esm_pool and self.device == "cuda" and (model_name == "esm2_3b" or "esm2_3b" in self.esm_pool):
                try:
                    if torch.cuda.mem_get_info()[0] < 14 * 1024**3:
                        self.esm_pool.clear()
                        gc.collect()
                        torch.cuda.empty_cache()
                except Exception:
                    pass
            m, alp = bsv._load_esm2_model(ckpt_path, self.device, use_low_prec=use_low_prec)
            self.esm_pool[model_name] = (weight_fp_key, m, alp, {})
            loaded_now = True
        _fp, m, alp, lpc = self.esm_pool[model_name]
        return m, alp, lpc, loaded_now

    def _ensure_mpnn(self, bsv: Any, *, model_type: str, mpnn_dir: Path, ckpt_path: Path, weight_fp_key: str) -> tuple[Any, int, dict[Any, Any], bool]:
        torch = self._torch
        loaded_now = False
        if model_type in self.mpnn_pool and self.mpnn_pool[model_type][0] != weight_fp_key:
            self.mpnn_pool.pop(model_type, None)
            gc.collect()
            if self.device == "cuda":
                torch.cuda.empty_cache()
        if model_type not in self.mpnn_pool:
            from _mpnn_gemmi import load_mpnn_model  # type: ignore
            mm, actx = load_mpnn_model(mpnn_dir, ckpt_path, model_type=model_type, device=self.device)
            self.mpnn_pool[model_type] = (weight_fp_key, mm, actx, {})
            loaded_now = True
        _fp, mm, actx, ecache = self.mpnn_pool[model_type]
        return mm, actx, ecache, loaded_now

    def __call__(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        bsv = _import_bio_scorer()
        op = str(payload.get("op") or "").strip().lower()
        if op == "esm2":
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
            m, alp, lpc, loaded_now = self._ensure_esm(
                bsv, model_name=model_name, ckpt_path=ckpt_path, weight_fp_key=weight_fp_key, use_low_prec=use_low_prec
            )
            scores = bsv._score_esm2_loaded(m, alp, chains, variants, self.device, lp_cache=lpc)
            self._bound_cache(lpc, 64)
            return {
                "scores": scores,
                "ckpt_loaded": loaded_now,
                "device": self.device,
                "device_prec": actual_prec,
                "pid": os.getpid(),
            }

        if op in ("mpnn_binding", "mpnn_keep"):
            model_type = str(payload["model_type"])
            mpnn_dir = Path(str(payload["mpnn_dir"]))
            ckpt_path = Path(str(payload["ckpt_path"]))
            weight_fp_key = str(payload["weight_fp_key"])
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
            mm, actx, ecache, loaded_now = self._ensure_mpnn(
                bsv, model_type=model_type, mpnn_dir=mpnn_dir, ckpt_path=ckpt_path, weight_fp_key=weight_fp_key
            )
            if op == "mpnn_binding":
                g1 = [str(c) for c in payload["g1"]]
                g2 = [str(c) for c in payload["g2"]]
                both = g1 + [c for c in g2 if c not in g1]
                c_sc = bsv._score_ligandmpnn_loaded(
                    mm, actx, structure, both, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=ecache, allow_other_chains=False,
                )
                m1_sc = bsv._score_ligandmpnn_loaded(
                    mm, actx, structure, g1, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=ecache, allow_other_chains=True,
                )
                m2_sc = bsv._score_ligandmpnn_loaded(
                    mm, actx, structure, g2, variants,
                    model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                    enc_cache=ecache, allow_other_chains=True,
                )
                m_sc = {vid: round(m1_sc[vid] + m2_sc[vid], 5) for vid, _ in variants}
                b_sc = {vid: round(c_sc[vid] - m_sc[vid], 5) for vid, _ in variants}
                self._bound_cache(ecache, 24)
                return {
                    "complex_dnll": c_sc,
                    "monomer_dnll": m_sc,
                    "bind_ddnll": b_sc,
                    "ckpt_loaded": loaded_now,
                    "device": self.device,
                    "pid": os.getpid(),
                }
            keep = [str(c) for c in payload["keep"]]
            d_sc = bsv._score_ligandmpnn_loaded(
                mm, actx, structure, keep, variants,
                model_type=model_type, num_orders=num_orders, seed=seed, device=self.device,
                enc_cache=ecache, allow_other_chains=False,
            )
            self._bound_cache(ecache, 24)
            return {"dnll": d_sc, "ckpt_loaded": loaded_now, "device": self.device, "pid": os.getpid()}

        raise ValueError(f"unsupported bio scorer hot op: {op!r}")

    def unload(self) -> None:
        torch = self._torch
        self.esm_pool.clear()
        self.mpnn_pool.clear()
        gc.collect()
        if self.device == "cuda" and torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()


def create_bio_scorer_handler() -> BioScorerHotHandler:
    return BioScorerHotHandler()
