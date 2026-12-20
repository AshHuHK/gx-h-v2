#!/usr/bin/env python3
"""Unified receptor-locked ProteinMPNN inverse folding (`mpnn-sequence-design@5`).

Runs in `control-plane-python` (Gemmi + PEP 660 `gx_bio_entity`, zero hand-rolled PDB/mmCIF
parsers) and invokes the foreign `ligandmpnn` Python worker subprocess strictly via files on disk
with explicit worker self-observation and host-enforced `disable_cross_node_reuse: true`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi
import gx_bio_entity as gbe

CAPABILITY = "mpnn-sequence-design@5"
ENV_ID = "control-plane-python"
WEIGHT_SETS = {
    "vanilla": "vanilla_model_weights",
    "soluble": "soluble_model_weights",
    "ca": "ca_model_weights",
}
AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}


class Refused(Exception):
    """Fail-closed validation or receptor-immutability refusal."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _child_env() -> dict[str, str]:
    return {**os.environ, "CUDA_VISIBLE_DEVICES": ""}


def _run(argv: list[str], *, cwd: Path | None = None) -> str:
    done = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, env=_child_env())
    if done.returncode != 0:
        raise Refused(
            f"{Path(argv[1]).name if len(argv) > 1 else argv[0]} exited {done.returncode}: "
            f"{(done.stderr or done.stdout or '').strip()[-600:]}"
        )
    return done.stdout


def _probe_worker_identity(worker_py: Path, out_json: Path) -> dict[str, Any]:
    """Ask the foreign worker interpreter to write its self-observed runtime metadata to a file."""
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "info = {'python_executable': sys.executable, 'python_version': sys.version.split()[0]}\n"
        "for mod in ('torch', 'numpy'):\n"
        "    try:\n"
        "        m = __import__(mod)\n"
        "        info[mod + '_version'] = getattr(m, '__version__', 'unknown')\n"
        "    except Exception as exc:\n"
        "        info[mod + '_version'] = f'unavailable:{type(exc).__name__}'\n"
        "Path(sys.argv[1]).write_text(json.dumps(info, indent=2) + '\\n', encoding='utf-8')\n"
    )
    _run([str(worker_py), "-I", "-B", "-c", code, str(out_json)])
    obs = json.loads(out_json.read_text(encoding="utf-8"))
    obs["observation_scope"] = "worker_self_reported_not_host_pinned"
    obs["declared_worker_entrypoint"] = str(worker_py)
    return obs


def _gemmi_to_clean_pdb_and_chains(
    src: Path, dest_pdb: Path
) -> dict[str, list[tuple[int, str, str]]]:
    """Use Gemmi to write a clean ProteinMPNN-compatible PDB and extract exact residue indexing."""
    bundle = gbe.parse_structure(src)
    polys = bundle.polymers()
    if not polys:
        raise Refused(f"{src.name}: zero polymer chains found")

    raw = src.read_bytes()
    low = src.name.lower()
    if low.endswith(".gz"):
        import gzip
        text = gzip.decompress(raw).decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    is_cif = low.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    if is_cif:
        st = gemmi.make_structure_from_block(gemmi.cif.read_string(text).sole_block())
    else:
        st = gemmi.read_pdb_string(text)
    if len(st) == 0:
        raise Refused(f"{src.name}: no coordinate model found")

    out_st = gemmi.Structure()
    out_model = gemmi.Model("1")
    chains: dict[str, list[tuple[int, str, str]]] = {}

    st.remove_hydrogens()
    st.remove_alternative_conformations()
    for ch in st[0]:
        cid = (ch.name.strip() or "A")[:1]
        new_ch = gemmi.Chain(cid)
        obs_rows: list[tuple[int, str, str]] = []
        for res in ch:
            if res.is_water():
                continue
            info = gemmi.find_tabulated_residue(res.name)
            if not info.is_amino_acid():
                continue
            rcopy = res.clone()
            if rcopy.name.upper() == "MSE":
                rcopy.name = "MET"
            if len(rcopy) == 0:
                continue
            rcopy.het_flag = "A"
            new_ch.add_residue(rcopy)
            ic = str(res.seqid.icode).strip() if res.seqid.icode not in (" ", "\x00", "") else ""
            aa1 = info.one_letter_code.upper() if (info.one_letter_code and info.one_letter_code != " ") else AA3.get(res.name.upper(), "X")
            obs_rows.append((int(res.seqid.num), ic, aa1))
        if len(new_ch) > 0:
            out_model.add_chain(new_ch)
            chains[cid] = obs_rows

    if len(out_model) == 0:
        raise Refused(f"{src.name}: no amino-acid polymer atoms available for ProteinMPNN")
    out_st.add_model(out_model)
    dest_pdb.write_text(out_st.make_pdb_string(), encoding="utf-8")
    return chains


def _header_fields(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in line.lstrip(">").split(","):
        if "=" in part:
            k, _, v = part.partition("=")
            fields[k.strip()] = v.strip()
    return fields


def _read_mpnn_fasta(fasta: Path) -> tuple[dict[str, str], str, list[dict[str, str]]]:
    native_hdr: dict[str, str] = {}
    native_seq = ""
    samples: list[dict[str, str]] = []
    cur_hdr: dict[str, str] | None = None
    reading_native = False
    for raw in fasta.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur_hdr = _header_fields(line)
            if not native_hdr:
                native_hdr = cur_hdr
                reading_native = True
            else:
                reading_native = False
            continue
        if reading_native:
            native_seq = line
            reading_native = False
        elif cur_hdr is not None:
            samples.append({**cur_hdr, "sequence": line})
            cur_hdr = None
    if not samples:
        raise Refused(f"{fasta.name} carries no designed sequence record")
    return native_hdr, native_seq, samples


def _num(val: str | None) -> float | None:
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _resolve_chain_design_plan(
    spec: dict[str, Any],
    chains: dict[str, list[tuple[int, str, str]]],
    *,
    binder_chain_param: str = "",
    lock_receptor: bool = True,
    allow_single_chain_redesign: bool = False,
) -> tuple[list[str], list[str], dict[str, Any]]:
    protected_roles = ("target", "receptor", "scaffold")
    binder_roles = ("binder", "design", "designed", "ligand_protein")
    entities = spec.get("entities") or []
    protected_declared = [
        e["chain"] for e in entities if isinstance(e, dict) and e.get("role") in protected_roles and e.get("chain")
    ]
    for tc in spec.get("target_chains") or []:
        if isinstance(tc, str) and tc not in protected_declared:
            protected_declared.append(tc)
    missing_targets = [c for c in protected_declared if c not in chains]
    if missing_targets:
        raise Refused(f"Protected target chains {missing_targets} absent from structure chains {sorted(chains)}")
    target_chains = [c for c in protected_declared if c in chains]

    explicit_spec_binders = [
        e["chain"] for e in entities if isinstance(e, dict) and e.get("role") in binder_roles and e.get("chain")
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    dc = spec.get("design_constraints") if isinstance(spec.get("design_constraints"), dict) else {}
    for src_list in (cm.get("designable_chains"), dc.get("designable_chains")):
        if isinstance(src_list, list):
            for c in src_list:
                if isinstance(c, str) and c not in explicit_spec_binders:
                    explicit_spec_binders.append(c)

    param_binders = [c.strip() for c in re.split(r"[,;\s]+", binder_chain_param.strip()) if c.strip()]
    if param_binders:
        missing = [c for c in param_binders if c not in chains]
        if missing:
            raise Refused(f"Requested binder_chain {missing} absent from structure chains {sorted(chains)}")
        if explicit_spec_binders:
            spec_present = [c for c in explicit_spec_binders if c in chains]
            if spec_present and set(param_binders) != set(spec_present):
                raise Refused(f"Conflicting binder_chain={param_binders} vs target_spec={spec_present}")
        designed = param_binders
    elif explicit_spec_binders:
        missing = [c for c in explicit_spec_binders if c not in chains]
        if missing:
            raise Refused(f"target_spec designable chain(s) {missing} absent from structure chains {sorted(chains)}")
        designed = explicit_spec_binders
    elif allow_single_chain_redesign and len(chains) == 1:
        designed = sorted(chains)
    else:
        raise Refused(
            f"missing_designable_chain_mapping: structure has chains {sorted(chains)} and target_spec declares "
            f"protected chains {target_chains} without explicit binder/design chain mapping."
        )

    overlap = sorted(set(designed) & set(target_chains))
    if overlap and (lock_receptor or not allow_single_chain_redesign):
        raise Refused(f"Designed chains {overlap} overlap locked protected chains {target_chains}")
    locked_chains = [ch for ch in sorted(chains) if ch not in designed]
    chain_mapping = {
        "target_to_structure_chain": {ch: ch for ch in target_chains},
        "designable_chains": list(designed),
        "locked_chains": list(locked_chains),
        "protected_roles_enforced": list(protected_roles),
        "single_chain_redesign_authorized": bool(allow_single_chain_redesign),
    }
    return designed, locked_chains, chain_mapping


def _parse_fixed_positions(
    spec: dict[str, Any],
    fixed_param: str,
    designed_chains: list[str],
    chains: dict[str, list[tuple[int, str, str]]],
) -> dict[str, list[int]]:
    fixed: dict[str, set[int]] = {ch: set() for ch in designed_chains}
    dc = spec.get("design_constraints") or {}
    raw_spec_fixed = dc.get("fixed_residues") or dc.get("fixed_positions")
    if isinstance(raw_spec_fixed, dict):
        for ch, vals in raw_spec_fixed.items():
            if ch in fixed and isinstance(vals, (list, tuple)):
                for v in vals:
                    fixed[ch].add(int(v))
    elif isinstance(raw_spec_fixed, list):
        for item in raw_spec_fixed:
            if isinstance(item, dict):
                ch = str(item.get("chain") or (designed_chains[0] if len(designed_chains) == 1 else "")).strip()
                pos = item.get("number", item.get("residue_number", item.get("position", item.get("seq_idx"))))
                if ch not in fixed or pos is None:
                    continue
                scheme = str(item.get("scheme") or ("author" if item.get("number") is not None else "1based")).lower()
                icode = str(item.get("insertion_code") or "").strip()
                if scheme == "author":
                    matched = [idx for idx, (n, ic, _aa) in enumerate(chains[ch], start=1) if n == int(pos) and ic == icode]
                    if not matched:
                        raise Refused(f"fixed residue {ch}:{pos}{icode} (scheme=author) not found")
                    fixed[ch].add(matched[0])
                else:
                    fixed[ch].add(int(pos))
    if fixed_param.strip():
        for seg in re.split(r"[;]+", fixed_param.strip()):
            seg = seg.strip()
            if not seg:
                continue
            if ":" in seg:
                ch, _, rest = seg.partition(":")
                ch = ch.strip()
                if ch not in fixed:
                    raise Refused(f"fixed_positions chain {ch!r} not in designed chains {designed_chains}")
                for tok in re.split(r"[,\s]+", rest.strip()):
                    if tok:
                        fixed[ch].add(int(tok))
            else:
                if len(designed_chains) != 1:
                    raise Refused(f"Ambiguous fixed_positions {seg!r} without chain prefix")
                for tok in re.split(r"[,\s]+", seg):
                    if tok:
                        fixed[designed_chains[0]].add(int(tok))
    out: dict[str, list[int]] = {}
    for ch in designed_chains:
        L = len(chains[ch])
        bad = [p for p in sorted(fixed[ch]) if p < 1 or p > L]
        if bad:
            raise Refused(f"fixed_positions for chain {ch} out of range 1..{L}: {bad}")
        if len(fixed[ch]) >= L:
            raise Refused(f"fixed_positions locks every residue of designed chain {ch}")
        out[ch] = sorted(fixed[ch])
    return out


def _verify_fasta_output(
    *,
    native_hdr: dict[str, str],
    samples: list[dict[str, str]],
    designed: list[str],
    locked: list[str],
    input_seqs: dict[str, str],
    fixed_by_chain: dict[str, list[int]],
    omit_aas: str,
) -> list[str]:
    def _split_list(val: str) -> list[str]:
        cleaned = val.strip().strip("[]")
        return [tok.strip().strip("'\"") for tok in re.split(r"[,;\s]+", cleaned) if tok.strip().strip("'\"")]

    d_order = _split_list(native_hdr.get("designed_chains", "")) or list(designed)
    f_order = _split_list(native_hdr.get("fixed_chains", "")) or list(locked)
    full_order = [*d_order, *f_order] if set(d_order) | set(f_order) == set(input_seqs) else sorted(input_seqs)

    verified: list[str] = []
    for pos, sample in enumerate(samples, start=1):
        segs = sample["sequence"].split("/")
        if len(segs) == len(full_order):
            by_ch = dict(zip(full_order, segs))
        elif len(segs) == len(designed):
            by_ch = {**{ch: input_seqs[ch] for ch in locked}, **dict(zip(designed, segs))}
        else:
            raise Refused(f"Sample {pos}: unexpected segment count {len(segs)} for chains {full_order}")
        for lch in locked:
            if by_ch.get(lch) != input_seqs[lch]:
                raise Refused(f"Receptor chain {lch} mutated in sample {pos}")
        out_segs = []
        for dch in designed:
            obs = by_ch[dch]
            if len(obs) != len(input_seqs[dch]):
                raise Refused(f"Sample {pos} chain {dch}: length mismatch {len(obs)} != {len(input_seqs[dch])}")
            for fp in fixed_by_chain.get(dch, ()):
                if obs[fp - 1] != input_seqs[dch][fp - 1]:
                    raise Refused(f"Sample {pos} chain {dch} fixed pos {fp} mutated")
            if omit_aas:
                fset = set(fixed_by_chain.get(dch, ()))
                for ridx, aa in enumerate(obs, start=1):
                    if ridx not in fset and aa in omit_aas:
                        raise Refused(f"Sample {pos} chain {dch} pos {ridx} contains omitted AA {aa!r}")
            out_segs.append(obs)
        verified.append("/".join(out_segs))
    return verified


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--mpnn-run", required=True, type=Path)
    ap.add_argument("--mpnn-parse", required=True, type=Path)
    ap.add_argument("--mpnn-assign-chains", required=True, type=Path)
    ap.add_argument("--mpnn-fixed-positions", required=True, type=Path)
    ap.add_argument("--mpnn-python", required=True, type=Path)
    ap.add_argument("--num-sequences", required=True, type=int)
    ap.add_argument("--sampling-temp", required=True, type=float)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--weights", required=True, choices=sorted(WEIGHT_SETS))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--omit-aas", default="")
    ap.add_argument("--lock-receptor-chains", default="true")
    ap.add_argument("--fixed-positions", default="")
    ap.add_argument("--allow-single-chain-redesign", default="false")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    lock_receptor = str(args.lock_receptor_chains).strip().lower() in ("true", "1", "yes")
    allow_single = str(args.allow_single_chain_redesign).strip().lower() in ("true", "1", "yes")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"target_spec must declare gx.target_spec/1 or gx.target_spec/2, got {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision must be 'permitted'")

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    omit_aas = "".join(sorted({c for c in (str(dc.get("excluded_amino_acids") or "") + args.omit_aas).upper() if "A" <= c <= "Z"}))
    repo = args.mpnn_run.resolve().parent
    worker_py = args.mpnn_python
    if not worker_py.exists():
        raise Refused(f"Foreign MPNN worker python missing: {worker_py}")

    input_structure_sha = sha256_file(args.structure)
    target_spec_sha = sha256_file(args.target_spec)

    with tempfile.TemporaryDirectory(dir=str(out)) as scratch:
        work = Path(scratch)
        pdb_dir = work / "pdbs"
        pdb_dir.mkdir()
        converted = pdb_dir / "input.pdb"
        chains = _gemmi_to_clean_pdb_and_chains(args.structure, converted)
        worker_obs = _probe_worker_identity(worker_py, work / "worker-identity.json")

        designed, locked, chain_mapping = _resolve_chain_design_plan(
            spec, chains,
            binder_chain_param=args.binder_chain,
            lock_receptor=lock_receptor,
            allow_single_chain_redesign=allow_single,
        )
        input_seqs = {ch: "".join(aa for _n, _ic, aa in rows) for ch, rows in chains.items()}
        fixed_by_chain = _parse_fixed_positions(spec, args.fixed_positions, designed, chains)

        parsed = work / "parsed.jsonl"
        _run([str(worker_py), "-I", "-B", str(args.mpnn_parse), f"--input_path={pdb_dir}", f"--output_path={parsed}"])

        run_argv = [
            str(worker_py), "-I", "-B", str(args.mpnn_run),
            "--jsonl_path", str(parsed),
            "--out_folder", str(work / "mpnn"),
            "--num_seq_per_target", str(args.num_sequences),
            "--sampling_temp", str(args.sampling_temp),
            "--seed", str(args.seed),
            "--batch_size", "1",
            "--path_to_model_weights", str(repo / WEIGHT_SETS[args.weights]),
        ]
        if omit_aas:
            run_argv += ["--omit_AAs", omit_aas]
        if locked:
            assigned = work / "assigned_chains.jsonl"
            _run([str(worker_py), "-I", "-B", str(args.mpnn_assign_chains),
                  f"--input_path={parsed}", f"--output_path={assigned}", f"--chain_list={' '.join(designed)}"])
            run_argv += ["--chain_id_jsonl", str(assigned)]
        chains_with_fixed = [ch for ch in designed if fixed_by_chain.get(ch)]
        if chains_with_fixed:
            fixed_jsonl = work / "fixed_positions.jsonl"
            pos_arg = ", ".join(" ".join(str(p) for p in fixed_by_chain[ch]) for ch in chains_with_fixed)
            _run([str(worker_py), "-I", "-B", str(args.mpnn_fixed_positions),
                  f"--input_path={parsed}", f"--output_path={fixed_jsonl}",
                  f"--chain_list={' '.join(chains_with_fixed)}", f"--position_list={pos_arg}"])
            run_argv += ["--fixed_positions_jsonl", str(fixed_jsonl)]

        stdout = _run(run_argv)
        produced = sorted((work / "mpnn" / "seqs").glob("*.fa"))
        if not produced:
            raise Refused("ProteinMPNN published no FASTA sequence file")
        native_hdr, _native_seq, samples = _read_mpnn_fasta(produced[0])

    verified_seqs = _verify_fasta_output(
        native_hdr=native_hdr, samples=samples, designed=designed, locked=locked,
        input_seqs=input_seqs, fixed_by_chain=fixed_by_chain, omit_aas=omit_aas,
    )

    cohort_id = f"mpnn4-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"
    seen_keys: dict[str, str] = {}
    candidates: list[dict[str, Any]] = []
    designed_records: list[dict[str, Any]] = []
    for pos, (sample, bseq) in enumerate(zip(samples, verified_seqs), start=1):
        canon_key = gbe.canonical_cyclic_key(bseq.replace("/", ""), chemistry)
        cid = f"mpnn-{pos:04d}"
        eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{cid}|{canon_key}|{input_structure_sha}".encode()).hexdigest()[:24]
        is_dup = canon_key in seen_keys
        if not is_dup:
            seen_keys[canon_key] = cid
        scores = []
        for mname, field, higher in (("mpnn_score", "score", False), ("mpnn_global_score", "global_score", False), ("seq_recovery", "seq_recovery", True)):
            val = _num(sample.get(field))
            if val is not None:
                scores.append({"metric": mname, "value": val, "unit": "1", "capability": CAPABILITY, "higher_is_better": higher})
        candidates.append({
            "candidate_id": cid,
            "member_id": cid,
            "evaluation_id": eval_id,
            "chemistry": chemistry,
            "sequence": bseq,
            "length": len(bseq.replace("/", "")),
            "canonical_entity_key": canon_key,
            "binder_chain": designed[0],
            "is_duplicate": is_dup,
            "scores": scores,
        })
        if not is_dup:
            designed_records.append({
                "candidate_id": cid,
                "binder_chain": designed[0],
                "sequence": bseq,
                "canonical_entity_key": canon_key,
                "mpnn_score": _num(sample.get("score")),
                "mpnn_global_score": _num(sample.get("global_score")),
            })
    designed_records.sort(key=lambda r: (r["mpnn_score"] if r["mpnn_score"] is not None else 999.0, r["candidate_id"]))

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "eval_role": "sequence_design",
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "architecture_family": "proteinmpnn",
            "stage_role": "sequence_design",
            "model_identity": {
                "model_name": native_hdr.get("model_name"),
                "weights_set": args.weights,
                "sampling_temp": float(args.sampling_temp),
                "designed_chains": ",".join(designed),
                "locked_receptor_chains": ",".join(locked),
                "omit_aas": omit_aas,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
            "worker_self_observation": worker_obs,
        },
        "lineage_chain": [{"capability": CAPABILITY, "architecture_family": "proteinmpnn", "stage_role": "sequence_design"}],
        "receptor_immutability": {"lock_receptor_chains": lock_receptor, "verified_zero_mutations": True, "locked_chains": locked},
        "chain_mapping": chain_mapping,
        "candidates": candidates,
        "denominators": {
            "generated": len(candidates),
            "distinct_entities": len(seen_keys),
            "evaluated": len(candidates),
            "locked_receptor_chains": len(locked),
            "receptor_mutations": 0,
        },
        "limitations": (
            "Control-plane Gemmi/gx_bio_entity wrapper invoking ProteinMPNN in the isolated ligandmpnn worker interpreter "
            "(host disables cross-node reuse; worker environment versions are worker self-observations, not host-pinned)."
        ),
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "designed-sequences.json").write_text(
        json.dumps({
            "schema": "gx.mpnn_designed_sequences/1",
            "cohort_id": cohort_id,
            "input_structure_sha256": input_structure_sha,
            "target_spec_sha256": target_spec_sha,
            "designed_chains": designed,
            "locked_receptor_chains": locked,
            "chain_mapping": chain_mapping,
            "fixed_positions_in_designed_chain": fixed_by_chain,
            "worker_self_observation": worker_obs,
            "unique_sequences": designed_records,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    (out / "upstream-run.log").write_text(stdout, encoding="utf-8")
    print(json.dumps({
        "sequences_generated": len(candidates),
        "distinct_entities": len(seen_keys),
        "designed_chains": designed,
        "locked_receptor_chains": locked,
        "receptor_mutations": 0,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
