#!/usr/bin/env python3
"""Offline GPU ColabDesign (AF2 backpropagation design & initial-guess scoring).

Runs strictly offline inside SSD GPU environment `colabdesign` using verified AF2
parameters under `science-weights/af2`. Supports:
- protocol='fixbb': fixed-backbone inverse folding / sequence optimization
- protocol='binder': de novo binder hallucination or binder redesign against a target chain + optional hotspots
- protocol='hallucination': de novo monomer hallucination
- protocol='partial': motif scaffolding / partial hallucination
- mode='design_3stage' | 'design_semigreedy' | 'predict' (PyRosetta-free AF2 initial-guess scoring!)
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Prevent JAX from preallocating most of GPU VRAM before importing jax/colabdesign.
os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLBACKEND", "Agg")

SCHEMA = "gx.colabdesign_af2/1"
PTM1_SHA256 = "5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84"
PTM1_BYTES = 373103340
MULTI1_SHA256 = "611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959"
MULTI1_BYTES = 373043148


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


def _cif_to_pdb(cif_path: Path, pdb_out: Path) -> Path:
    """Minimal self-contained mmCIF -> PDB converter for ColabDesign prep_pdb."""
    text = cif_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    n = len(lines)
    i = 0
    pdb_lines: list[str] = []
    serial = 1
    while i < n:
        if lines[i].strip() != "loop_":
            i += 1
            continue
        i += 1
        cols: list[str] = []
        while i < n and lines[i].strip().startswith("_"):
            cols.append(lines[i].strip().split()[0])
            i += 1
        if not any(c.startswith("_atom_site.") for c in cols):
            continue
        col_idx = {c: idx for idx, c in enumerate(cols)}
        ig = col_idx.get("_atom_site.group_PDB", -1)
        iat = col_idx.get("_atom_site.label_atom_id", col_idx.get("_atom_site.auth_atom_id", -1))
        ialt = col_idx.get("_atom_site.label_alt_id", -1)
        icomp = col_idx.get("_atom_site.label_comp_id", col_idx.get("_atom_site.auth_comp_id", -1))
        ich = col_idx.get("_atom_site.auth_asym_id", col_idx.get("_atom_site.label_asym_id", -1))
        iseq = col_idx.get("_atom_site.auth_seq_id", col_idx.get("_atom_site.label_seq_id", -1))
        ix = col_idx.get("_atom_site.Cartn_x", -1)
        iy = col_idx.get("_atom_site.Cartn_y", -1)
        iz = col_idx.get("_atom_site.Cartn_z", -1)
        iocc = col_idx.get("_atom_site.occupancy", -1)
        ib = col_idx.get("_atom_site.B_iso_or_equiv", -1)
        iel = col_idx.get("_atom_site.type_symbol", -1)
        imod = col_idx.get("_atom_site.pdbx_PDB_model_num", -1)
        while i < n:
            s = lines[i].strip()
            if not s or s.startswith("#"):
                i += 1
                continue
            if s.startswith(("loop_", "_", "data_", "save_")):
                break
            toks = s.split()
            i += 1
            if len(toks) < len(cols):
                continue
            if imod >= 0 and toks[imod] not in ("1", ".", "?"):
                continue
            grp = toks[ig] if ig >= 0 else "ATOM"
            if grp != "ATOM":
                continue
            alt = toks[ialt] if ialt >= 0 else "."
            if alt not in (".", "?", "A", "1"):
                continue
            atom = toks[iat].strip("'\"")
            comp = toks[icomp].strip("'\"")[:3]
            chain = (toks[ich].strip("'\"") or "A")[0]
            try:
                resseq = int(re.sub(r"[^0-9-]", "", toks[iseq]))
                x, y, z = float(toks[ix]), float(toks[iy]), float(toks[iz])
            except ValueError:
                continue
            occ = float(toks[iocc]) if (iocc >= 0 and toks[iocc] not in (".", "?")) else 1.0
            bfac = float(toks[ib]) if (ib >= 0 and toks[ib] not in (".", "?")) else 0.0
            elem = (toks[iel].strip("'\"") if iel >= 0 else atom[0])[:2]
            atom_fmt = f"{atom:<4s}" if len(atom) == 4 else f" {atom:<3s}"
            pdb_lines.append(
                f"ATOM  {serial:5d} {atom_fmt} {comp:>3s} {chain:1s}{resseq:4d}    "
                f"{x:8.3f}{y:8.3f}{z:8.3f}{occ:6.2f}{bfac:6.2f}          {elem:>2s}\n"
            )
            serial += 1
    if not pdb_lines:
        raise Refused(f"Failed to convert mmCIF {cif_path.name} to PDB: no ATOM records found")
    pdb_lines.append("END\n")
    pdb_out.write_text("".join(pdb_lines), encoding="utf-8")
    return pdb_out


def _parse_target_spec_hints(target_spec_path: Path, input_sha: str) -> tuple[str, str]:
    """Return (target_chain, hotspots_csv) from optional gx.target_spec/1|2."""
    if not target_spec_path.is_file() or sha256_file(target_spec_path) == input_sha:
        return "", ""
    try:
        doc = json.loads(target_spec_path.read_text(encoding="utf-8"))
    except ValueError:
        return "", ""
    if not isinstance(doc, dict):
        return "", ""
    chain = str(
        doc.get("target_chain_id")
        or doc.get("receptor_chain_id")
        or (doc.get("target") or {}).get("chain_id")
        or ""
    ).strip()
    if not chain:
        for ent in doc.get("entities") or []:
            if isinstance(ent, dict) and ent.get("role") in ("target", "receptor") and ent.get("chain"):
                chain = str(ent["chain"]).strip()
                break
    hs_tokens: list[str] = []
    for hr in doc.get("hotspot_residues") or []:
        if isinstance(hr, dict):
            c = str(hr.get("chain") or chain or "A").strip()
            num = hr.get("number") if hr.get("number") is not None else hr.get("residue_number")
            if num is not None:
                hs_tokens.append(f"{c}{num}")
        elif isinstance(hr, (int, str)) and str(hr).strip():
            hs_tokens.append(str(hr).strip())
    return chain, ",".join(hs_tokens)


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return round(f, 6) if (f == f) else None
    except (TypeError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--weights-ptm", required=True, type=Path)
    ap.add_argument("--weights-multimer", required=True, type=Path)
    ap.add_argument("--protocol", required=True, choices=("fixbb", "binder", "hallucination", "partial"))
    ap.add_argument("--mode", required=True, choices=("design_3stage", "design_semigreedy", "predict"))
    ap.add_argument("--use-multimer", required=True)
    ap.add_argument("--initial-guess", required=True)
    ap.add_argument("--target-chain", default="")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--binder-len", required=True, type=int)
    ap.add_argument("--hotspots", default="")
    ap.add_argument("--soft-iters", required=True, type=int)
    ap.add_argument("--temp-iters", required=True, type=int)
    ap.add_argument("--hard-iters", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--rm-aa", default="C")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    use_multimer = _bool(args.use_multimer)
    initial_guess = _bool(args.initial_guess)

    # Verify offline AF2 weight integrity
    for label, path, exp_bytes, exp_sha in (
        ("params_model_1_ptm.npz", args.weights_ptm, PTM1_BYTES, PTM1_SHA256),
        ("params_model_1_multimer_v3.npz", args.weights_multimer, MULTI1_BYTES, MULTI1_SHA256),
    ):
        if not path.is_file() or path.stat().st_size != exp_bytes:
            raise Refused(f"{label} absent or wrong size at {path}")
        got = sha256_file(path)
        if got != exp_sha:
            raise Refused(f"{label} SHA-256 mismatch ({got} != {exp_sha})")

    input_sha = sha256_file(args.input)
    ts_chain, ts_hotspots = _parse_target_spec_hints(args.target_spec, input_sha)
    target_chain = args.target_chain.strip() or ts_chain or "A"
    binder_chain = args.binder_chain.strip() or None
    hotspots = args.hotspots.strip() or ts_hotspots or None
    rm_aa = args.rm_aa.strip() or None

    args.out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    import jax
    import jax.util as _jax_util
    if not hasattr(_jax_util, "wraps"):
        import functools as _functools
        try:
            from jax._src.util import wraps as _jax_wraps
        except ImportError:
            def _jax_wraps(wrapped, namestr="{fun}", docstr="{doc}", **kwargs):
                return _functools.wraps(wrapped)
        setattr(_jax_util, "wraps", _jax_wraps)
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        pdb_path: Path | None = None
        if args.protocol in ("fixbb", "binder", "partial"):
            raw_head = args.input.read_text(encoding="utf-8", errors="replace")[:4000]
            if args.input.suffix.lower() in (".cif", ".mmcif") or "_atom_site." in raw_head:
                pdb_path = _cif_to_pdb(args.input, work / "input.pdb")
            elif args.input.suffix.lower() == ".pdb" or re.search(r"^ATOM\s+\d+", raw_head, re.MULTILINE):
                pdb_path = args.input
            else:
                raise Refused(f"Protocol {args.protocol!r} requires a PDB or mmCIF structure input, got {args.input.name}")

        use_templates = (args.protocol == "binder") or initial_guess
        if use_multimer:
            model_names = [f"model_{k}_multimer_v3" for k in range(1, args.num_models + 1)]
        else:
            max_m = min(args.num_models, 2 if use_templates else 5)
            model_names = [f"model_{k}_ptm" for k in range(1, max_m + 1)]

        af = mk_af_model(
            protocol=args.protocol,
            use_multimer=use_multimer,
            use_templates=use_templates,
            initial_guess=initial_guess,
            data_dir=str(args.data_dir),
            model_names=model_names,
        )

        if args.protocol == "fixbb":
            af.prep_inputs(pdb_filename=str(pdb_path), chain=target_chain)
        elif args.protocol == "binder":
            prep_kw: dict[str, Any] = {
                "pdb_filename": str(pdb_path),
                "chain": target_chain,
            }
            if binder_chain:
                prep_kw["binder_chain"] = binder_chain
            else:
                prep_kw["binder_len"] = args.binder_len
            if hotspots:
                prep_kw["hotspot"] = hotspots
            af.prep_inputs(**prep_kw)
        elif args.protocol == "hallucination":
            af.prep_inputs(length=args.binder_len)
        elif args.protocol == "partial":
            if not hotspots:
                raise Refused("Protocol 'partial' requires hotspots/pos specification (e.g. 'A10-30')")
            af.prep_inputs(pdb_filename=str(pdb_path), chain=target_chain, pos=hotspots, length=args.binder_len)

        restart_kw: dict[str, Any] = {"seed": args.seed}
        if rm_aa and args.mode != "predict":
            restart_kw["rm_aa"] = rm_aa
        if args.mode == "predict" and (args.protocol in ("fixbb", "partial") or (args.protocol == "binder" and binder_chain)):
            restart_kw["mode"] = "wt"
        af.restart(**restart_kw)

        eff_models = len(af._model_names)
        if args.mode == "predict":
            af.predict(num_recycles=args.num_recycles, num_models=eff_models, seed=args.seed, verbose=True)
            use_best = False
        elif args.mode == "design_semigreedy":
            af.design_pssm_semigreedy(
                soft_iters=args.soft_iters,
                hard_iters=max(args.hard_iters, 1),
                tries=8,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                ramp_models=False,
                verbose=1,
            )
            use_best = True
        else:
            if args.soft_iters + args.temp_iters + args.hard_iters <= 0:
                raise Refused("design_3stage requires soft_iters + temp_iters + hard_iters > 0")
            af.design_3stage(
                soft_iters=args.soft_iters,
                temp_iters=args.temp_iters,
                hard_iters=args.hard_iters,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                verbose=1,
            )
            use_best = True

        best_pdb = args.out / "best_design.pdb"
        af.save_pdb(str(best_pdb), get_best=use_best)
        seqs = af.get_seqs(get_best=use_best)
        best_aux = af._tmp["best"]["aux"] if (use_best and "aux" in af._tmp.get("best", {})) else af.aux
        log_row = dict(best_aux.get("log") or {})
        traj_steps = len(af._tmp.get("log") or [])

    log_text = log_buf.getvalue()
    (args.out / "upstream-run.log").write_text(log_text, encoding="utf-8")

    fasta_lines: list[str] = []
    for idx, seq in enumerate(seqs):
        fasta_lines.append(f">colabdesign_{args.protocol}_{idx} seed={args.seed}\n{seq}\n")
    fasta_path = args.out / "sequences.fasta"
    fasta_path.write_text("".join(fasta_lines), encoding="utf-8")

    plddt_frac = _to_float_or_none(log_row.get("plddt"))
    plddt_100 = round(plddt_frac * 100.0, 4) if plddt_frac is not None else None
    ptm = _to_float_or_none(log_row.get("ptm"))
    iptm = _to_float_or_none(log_row.get("i_ptm"))
    loss = _to_float_or_none(log_row.get("loss"))
    pae = _to_float_or_none(log_row.get("pae"))
    ipae = _to_float_or_none(log_row.get("i_pae"))
    rmsd = _to_float_or_none(log_row.get("rmsd"))
    seqid = _to_float_or_none(log_row.get("seqid"))
    elapsed = round(time.monotonic() - started, 2)

    record = {
        "schema": SCHEMA,
        "request_sha256": input_sha,
        "protocol": args.protocol,
        "mode": args.mode,
        "settings": {
            "use_multimer": use_multimer,
            "initial_guess": initial_guess,
            "target_chain": target_chain,
            "binder_chain": binder_chain,
            "binder_len": args.binder_len,
            "hotspots": hotspots,
            "soft_iters": args.soft_iters,
            "temp_iters": args.temp_iters,
            "hard_iters": args.hard_iters,
            "num_recycles": args.num_recycles,
            "num_models": eff_models,
            "model_names": model_names,
            "seed": args.seed,
            "rm_aa": rm_aa,
        },
        "weights": [
            {"file": "params_model_1_ptm.npz", "sha256": PTM1_SHA256, "bytes": PTM1_BYTES},
            {"file": "params_model_1_multimer_v3.npz", "sha256": MULTI1_SHA256, "bytes": MULTI1_BYTES},
        ],
        "environment": {
            "python": sys.version.split()[0],
            "jax": jax.__version__,
            "devices": [str(d) for d in jax.devices()],
        },
        "offline": {"downloads_attempted": 0},
        "designed_sequences": seqs,
        "best_design_pdb": {
            "file": "best_design.pdb",
            "sha256": sha256_file(best_pdb),
            "bytes": best_pdb.stat().st_size,
        },
        "best": {
            "plddt": plddt_100,
            "plddt_fraction": plddt_frac,
            "ptm": ptm,
            "i_ptm": iptm,
            "loss": loss,
            "pae": pae,
            "i_pae": ipae,
            "rmsd": rmsd,
            "seqid": seqid,
        },
        "denominators": {
            "designs_written": len(seqs),
            "trajectory_steps": traj_steps,
        },
        "elapsed_seconds": elapsed,
        "limitations": (
            "Runs inside SSD GPU environment colabdesign (JAX 0.7.1 CUDA, colabdesign 1.1.3) strictly offline "
            "using local AF2 parameters. Does not run PyRosetta interface scoring or OpenMM relaxation; "
            "pair with bindcraft-binder-campaign@2 or rosetta-interface-filter@2 when Rosetta energetics are required, "
            "and with orthogonal refolding (AF3 / Protenix / ColabFold) before experimental selection."
        ),
    }
    (args.out / "design.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
