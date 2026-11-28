#!/usr/bin/env python3
"""Design sequences for a supplied backbone with ProteinMPNN and return a CandidateCohort.

Runs the upstream entrypoints unchanged (parse_multiple_chains.py, the optional helper
dictionaries, protein_mpnn_run.py) and reads their own receipts back, rather than
reimplementing the model. The model name, repository commit and seed reported by the
upstream FASTA header are carried into the cohort.

Accepts any compliant backbone. There is no target whitelist.

Residue numbering: the upstream fixed-position helper counts 1-based positions along each
parsed chain, which is not the author numbering of a deposit. A fixed residue that cannot
be located in the parsed chain is an error, never a silently shifted position.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E",
    "GLY": "G", "HIS": "H", "ILE": "I", "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F",
    "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
WEIGHT_SETS = {"vanilla": "vanilla_model_weights", "soluble": "soluble_model_weights",
               "ca": "ca_model_weights"}


class Refused(Exception):
    """A scientifically meaningful refusal: the field that is wrong is named."""


def _child_env() -> dict[str, str]:
    """Keep the run on the CPU the manifest actually reserves.

    Torch would otherwise claim a visible CUDA device, and the Job's resource accounting
    would describe a CPU reservation while a GPU did the work. A GPU-backed variant needs
    GPU resources in its own manifest and the station's gpu_jobs switch.
    """
    return {**os.environ, "CUDA_VISIBLE_DEVICES": ""}


def _run(argv: list[str], *, cwd: Path | None = None) -> str:
    done = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                          env=_child_env())
    if done.returncode != 0:
        raise Refused(f"{Path(argv[1]).name} exited {done.returncode}: "
                      f"{(done.stderr or done.stdout or '').strip()[-600:]}")
    return done.stdout


def _chain_residues(path: Path) -> dict[str, list[tuple[int, str, str]]]:
    """Per chain, the positions in the index space the upstream parser will build.

    This reproduces ``helper_scripts/parse_multiple_chains.py`` rather than inventing a
    second convention, because the fixed-position helper counts along *that* sequence:

    * only ATOM lines are read, and a HETATM selenomethionine is rewritten to ATOM/MET,
      so MSE occupies a position while water and other hetero groups do not;
    * positions span the whole author-number range, and a gap in the numbering emits a
      placeholder position, so the index is not the count of observed residues;
    * each insertion code at one number occupies its own position, in sorted order.

    Returns (author_number, insertion_code, one_letter) per position, with "-" for a gap.
    Getting this wrong would shift every fixed position after a modified residue or a
    numbering gap and silently hold the wrong residue.
    """
    observed: dict[str, dict[int, dict[str, str]]] = {}
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.rstrip()
        if line[:6] == "HETATM" and line[17:20] == "MSE":
            line = line.replace("HETATM", "ATOM  ").replace("MSE", "MET")
        if line[:4] != "ATOM":
            continue
        chain = line[21:22]
        number_field = line[22:27].strip()
        if not number_field:
            continue
        if number_field[-1].isalpha():
            icode, number = number_field[-1], number_field[:-1]
        else:
            icode, number = "", number_field
        try:
            position = int(number)
        except ValueError:
            continue
        observed.setdefault(chain, {}).setdefault(position, {}).setdefault(
            icode, line[17:20].strip().upper())
    chains: dict[str, list[tuple[int, str, str]]] = {}
    for chain, residues in observed.items():
        rows: list[tuple[int, str, str]] = []
        for number in range(min(residues), max(residues) + 1):
            if number in residues:
                for icode in sorted(residues[number]):
                    rows.append((number, icode, AA3.get(residues[number][icode], "X")))
            else:
                rows.append((number, "", "-"))
        if rows:
            chains[chain] = rows
    if not chains:
        raise Refused(f"no ATOM polymer position was found in {path.name}")
    return chains


def _as_pdb(path: Path, workdir: Path) -> Path:
    """Upstream parses .pdb. Convert an mmCIF rather than refusing the usual archive format."""
    if path.suffix.lower() not in (".cif", ".mmcif"):
        target = workdir / "input.pdb"
        shutil.copyfile(path, target)
        return target
    from Bio.PDB import MMCIFParser, PDBIO

    structure = MMCIFParser(QUIET=True).get_structure("target", str(path))
    target = workdir / "input.pdb"
    writer = PDBIO()
    writer.set_structure(structure)
    writer.save(str(target))
    return target


def _target_spec(path: Path | None) -> dict:
    if path is None:
        return {}
    spec = json.loads(path.read_text(encoding="utf-8"))
    if spec.get("schema") != "gx.target_spec/1":
        raise Refused("target_spec must declare schema gx.target_spec/1")
    screening = spec.get("screening")
    if screening and screening.get("decision") != "permitted":
        raise Refused(f"the target's recorded screening decision is {screening.get('decision')!r}; "
                      "this method runs only on a permitted target")
    return spec


def _designed_chains(spec: dict, chains: dict) -> list[str]:
    """Chains the caller wants redesigned. Default: every chain in the backbone."""
    wanted = [entity["chain"] for entity in spec.get("entities", [])
              if entity.get("role") in ("binder", "scaffold")]
    if not wanted:
        return sorted(chains)
    missing = [name for name in wanted if name not in chains]
    if missing:
        raise Refused(f"entities name chain(s) {missing} that the backbone does not contain; "
                      f"present: {sorted(chains)}")
    return wanted


def _fixed_positions(spec: dict, chains: dict) -> dict[str, list[int]]:
    """Map author-numbered fixed residues onto 1-based parsed positions per chain."""
    requested = spec.get("design_constraints", {}).get("fixed_residues", [])
    out: dict[str, list[int]] = {}
    for ref in requested:
        chain = ref["chain"]
        if chain not in chains:
            raise Refused(f"fixed residue names chain {chain!r}, absent from the backbone")
        scheme = ref.get("scheme", "author")
        if scheme != "author":
            raise Refused(f"fixed residue uses the {scheme!r} numbering scheme; supply author "
                          "numbering, or a numbering crosswalk this method can apply")
        icode = (ref.get("insertion_code") or "").strip()
        index = next((position for position, (number, code, _letter)
                      in enumerate(chains[chain], start=1)
                      if number == ref["number"] and code == icode), None)
        if index is None:
            raise Refused(f"fixed residue {chain}{ref['number']}{icode} is not a parsed polymer "
                          "position in this backbone; it may be unobserved in the coordinates")
        if chains[chain][index - 1][2] == "-":
            raise Refused(f"fixed residue {chain}{ref['number']}{icode} falls on a gap in the "
                          "author numbering: the backbone has no coordinates there, so holding "
                          "it fixed would hold a placeholder")
        expected = ref.get("expected_residue")
        if expected:
            observed = chains[chain][index - 1][2]
            want = AA3.get(expected.upper(), expected.upper()) if len(expected) == 3 else expected.upper()
            if observed != want:
                raise Refused(f"fixed residue {chain}{ref['number']}{icode} is {observed} in the "
                              f"coordinates, not the asserted {expected}")
        out.setdefault(chain, []).append(index)
    return {chain: sorted(set(values)) for chain, values in out.items()}


def _minimal_rotation(sequence: str) -> str:
    """Lexicographically smallest rotation: the identity key for a head-to-tail macrocycle."""
    if not sequence:
        return sequence
    doubled = sequence + sequence
    return min(doubled[index:index + len(sequence)] for index in range(len(sequence)))


def _canonical_key(sequence: str, chemistry: str) -> str:
    return _minimal_rotation(sequence) if chemistry == "head_to_tail_amide" else sequence


def _header_fields(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in line.lstrip(">").split(","):
        if "=" in part:
            key, _, value = part.partition("=")
            fields[key.strip()] = value.strip()
    return fields


def _read_cohort(fasta: Path) -> tuple[dict, list[dict]]:
    """Upstream writes the native record first, then one record per sample."""
    native: dict[str, str] = {}
    samples: list[dict] = []
    header: dict[str, str] | None = None
    for raw in fasta.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            header = _header_fields(line)
            if not native:
                native = header
                header = None
            continue
        if header is not None:
            samples.append({**header, "sequence": line})
            header = None
    if not samples:
        raise Refused(f"{fasta.name} carries no designed sequence record")
    return native, samples


def _number(value: str | None) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path,
                    help="Backbone to design onto, as mmCIF or PDB")
    ap.add_argument("--target-spec", required=True, type=Path,
                    help="gx.target_spec/1 naming the chains, fixed residues, chemistry and "
                         "the station's screening receipt")
    ap.add_argument("--mpnn-run", required=True, type=Path)
    ap.add_argument("--mpnn-parse", required=True, type=Path)
    ap.add_argument("--mpnn-assign-chains", required=True, type=Path)
    ap.add_argument("--mpnn-fixed-positions", required=True, type=Path)
    ap.add_argument("--num-sequences", required=True, type=int)
    ap.add_argument("--sampling-temp", required=True, type=float)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--weights", required=True, choices=sorted(WEIGHT_SETS))
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    if args.num_sequences < 1:
        raise Refused("num_sequences must be at least 1")
    if not 0 < args.sampling_temp <= 1.0:
        raise Refused("sampling_temp must be within (0, 1]")

    structure = args.structure
    spec = _target_spec(args.target_spec)
    chemistry = spec.get("design_constraints", {}).get("chemistry", "linear")

    repo = args.mpnn_run.resolve().parent
    with tempfile.TemporaryDirectory(dir=str(args.out)) as scratch:
        work = Path(scratch)
        pdb_dir = work / "pdbs"
        pdb_dir.mkdir()
        # Index positions from the very file upstream will parse, so the two index
        # spaces agree by construction.
        converted = _as_pdb(structure, pdb_dir)
        chains = _chain_residues(converted)
        designed = _designed_chains(spec, chains)
        fixed = _fixed_positions(spec, chains)

        parsed = work / "parsed.jsonl"
        _run([sys.executable, "-B", str(args.mpnn_parse),
              f"--input_path={pdb_dir}", f"--output_path={parsed}"])

        run_argv = [sys.executable, "-B", str(args.mpnn_run),
                    "--jsonl_path", str(parsed),
                    "--out_folder", str(work / "mpnn"),
                    "--num_seq_per_target", str(args.num_sequences),
                    "--sampling_temp", str(args.sampling_temp),
                    "--seed", str(args.seed),
                    "--batch_size", "1",
                    "--path_to_model_weights", str(repo / WEIGHT_SETS[args.weights])]

        if set(designed) != set(chains):
            assigned = work / "assigned_chains.jsonl"
            _run([sys.executable, "-B", str(args.mpnn_assign_chains),
                  f"--input_path={parsed}", f"--output_path={assigned}",
                  f"--chain_list={' '.join(designed)}"])
            run_argv += ["--chain_id_jsonl", str(assigned)]
        if fixed:
            positions = work / "fixed_positions.jsonl"
            order = [chain for chain in designed if chain in fixed]
            _run([sys.executable, "-B", str(args.mpnn_fixed_positions),
                  f"--input_path={parsed}", f"--output_path={positions}",
                  "--chain_list=" + " ".join(order),
                  "--position_list=" + ", ".join(
                      " ".join(str(index) for index in fixed[chain]) for chain in order)])
            run_argv += ["--fixed_positions_jsonl", str(positions)]

        stdout = _run(run_argv)
        produced = sorted((work / "mpnn" / "seqs").glob("*.fa"))
        if not produced:
            raise Refused("the upstream run published no sequence file")
        native, samples = _read_cohort(produced[0])

    capability = os.environ.get("GX_CAPABILITY", "mpnn-sequence-design@1")
    candidates = []
    seen: dict[str, str] = {}
    for position, sample in enumerate(samples, start=1):
        sequence = sample["sequence"]
        key = _canonical_key(sequence, chemistry)
        candidate = {
            "candidate_id": f"mpnn-{position:04d}",
            "chemistry": chemistry,
            "sequence": sequence,
            "length": len(sequence),
            "canonical_entity_key": key,
            "provenance_routes": [{"stage": "sequence_design", "capability": capability,
                                   "note": f"temperature {sample.get('T')}, sample {sample.get('sample')}"}],
            "scores": [],
        }
        for metric, field, better_high in (("mpnn_score", "score", False),
                                           ("mpnn_global_score", "global_score", False),
                                           ("seq_recovery", "seq_recovery", True)):
            value = _number(sample.get(field))
            if value is not None:
                candidate["scores"].append({
                    "metric": metric, "value": value, "unit": "1", "capability": capability,
                    "higher_is_better": better_high,
                    "scope": {"designed_chains": ",".join(designed),
                              "sampling_temp": args.sampling_temp,
                              "native_reference_score": _number(native.get("score"))},
                })
        if key in seen:
            candidate["provenance_routes"].append(
                {"stage": "dedup", "capability": capability,
                 "input_candidate_id": seen[key],
                 "note": "same chemical entity as this earlier candidate; not independent support"})
        else:
            seen[key] = candidate["candidate_id"]
        candidates.append(candidate)

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"mpnn-{args.seed}-{len(candidates)}",
        "target_id": spec.get("target_id", structure.stem),
        "produced_by": {
            "capability": capability,
            "env_id": os.environ.get("GX_ENV_ID", "ligandmpnn"),
            "model_identity": {
                "model_name": native.get("model_name"),
                "git_hash": native.get("git_hash"),
                "weights_set": args.weights,
                "sampling_temp": args.sampling_temp,
                "native_score": _number(native.get("score")),
                "designed_chains": ",".join(designed),
                "fixed_positions": json.dumps(fixed, sort_keys=True) if fixed else None,
            },
            "randomness": {"mode": "seeded", "seed": args.seed},
        },
        "candidates": candidates,
        "denominators": {
            "generated": len(candidates),
            "distinct_entities": len(seen),
            "evaluated": len(candidates),
            "stage_counts": [{"stage": "sequence_design", "entered": 1, "survived": len(candidates)},
                             {"stage": "dedup", "entered": len(candidates), "survived": len(seen)}],
        },
        "limitations": (
            "Inverse folding scores the compatibility of a sequence with a supplied backbone. "
            "They are not a measurement of expression, folding, stability, binding or activity, "
            "and a cyclic chemistry carried through from the target is a claim about the input, "
            "not something this method verified."
        ),
    }
    (args.out / "candidate-cohort.json").write_text(
        json.dumps(cohort, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (args.out / "upstream-run.log").write_text(stdout, encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as refusal:
        print(f"REFUSED: {refusal}", file=sys.stderr)
        raise SystemExit(2)
