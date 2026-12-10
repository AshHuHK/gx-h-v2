#!/usr/bin/env python
"""Generate binder backbones with RFdiffusion4 against any supplied target.

The contract is gx.target_spec/1 in, gx.candidate_cohort/1 out. Everything upstream-shaped
is built here from declared TargetSpec fields, so the plugin layer never asks a caller to
hand-write a condition spec, and never silently designs against something other than what
the spec names.

Three things in here exist because getting them wrong is silent rather than loud.

Numbering. The upstream contig (``A10-60``) and the upstream selection path
(``sel('A/*/[45, 46, 82]')``) both address residues by the structure's author numbering.
This reads the same author numbering out of the structure and reports every residue it
matched, so a hotspot aimed at the wrong index space shows up as a hotspot that was not
found rather than as a binder pointed somewhere else.

Absent hotspots. A requested hotspot that is not in the target would otherwise be dropped
on the floor, and the run would succeed having conditioned on fewer sites than asked. That
is a different experiment, so it is counted separately, named in the receipt, and refused
outright when none of the requested hotspots can be found.

Identity leak. RFD4's atom37 slots fingerprint the amino acid, so conditioning on any
sidechain atom also fixes that residue's identity. The rigid group here is restricted to
N, CA, C and O, and the target sequence is supplied deliberately through C_SEQ.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

BACKBONE = ("N", "CA", "C", "O")
# The four names above leak nothing. Anything else in a rigid group fixes the residue type.


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def read_structure(path: Path) -> dict[str, dict[int, str]]:
    """Read deposited polymer IDs in AtomWorks' coordinate namespace for the input inventory."""
    from atomworks.io.transforms.categories import category_to_dict
    from atomworks.io.utils.chain_info import build_chain_info
    from atomworks.io.utils.io_utils import get_structure, read_any

    source = read_any(path)
    block = getattr(source, "block", {})
    fields = ["occupancy"]
    if "label_entity_id" in block.get("atom_site", {}):
        fields.append("label_entity_id")
    atoms = get_structure(source, model=1, extra_fields=fields)
    categories = {name: category_to_dict(block[name]) for name in ("entity", "entity_poly")
                  if name in block and "label_entity_id" in fields}
    chains = build_chain_info(atoms, **categories)
    placed = atoms.occupancy > 0
    observed = collections.defaultdict(dict)
    for chain, number, residue in zip(atoms.chain_id[placed], atoms.res_id[placed], atoms.res_name[placed]):
        if chains[chain]["is_polymer"]:
            observed[str(chain)][int(number)] = str(residue)
    return dict(observed)


def target_chain(spec: dict, chains: dict) -> str:
    """The chain the TargetSpec names as the target, refusing an ambiguous spec loudly."""
    entities = spec.get("entities") or []
    named = [entity.get("chain") for entity in entities
             if entity.get("role") in ("target", "receptor", "scaffold")]
    candidates = [chain for chain in named if chain in chains]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise SystemExit(f"the TargetSpec names {len(candidates)} target chains {candidates}; "
                         "this method designs against exactly one, so split the request")
    if named:
        raise SystemExit(f"the TargetSpec names target chain(s) {named}, and the structure has "
                         f"{sorted(chains)}; the spec and the structure disagree")
    if len(chains) == 1:
        return next(iter(chains))
    raise SystemExit(f"the TargetSpec names no target chain and the structure has "
                     f"{sorted(chains)}; name one with entities[].role")


def hotspots(spec: dict, chain: str, residues: dict[int, str]) -> tuple[list[int], list[dict]]:
    """Requested hotspots split into those present in the target and those that are not."""
    found: list[int] = []
    missing: list[dict] = []
    for entry in spec.get("hotspot_residues") or []:
        if isinstance(entry, dict):
            where, number = entry.get("chain", chain), entry.get("residue_number")
        else:
            where, number = chain, entry
        if not isinstance(number, int) or isinstance(number, bool):
            missing.append({"requested": entry, "why": "residue_number is not an integer"})
            continue
        if where != chain:
            missing.append({"requested": entry, "why": f"names chain {where}, not the target "
                                                       f"chain {chain}"})
        elif number not in residues:
            missing.append({"requested": entry, "why": f"author residue {number} is not present "
                                                       f"in chain {chain}"})
        else:
            found.append(number)
    return sorted(set(found)), missing


def condition_spec(structure: Path, chain: str, residues: dict[int, str],
                   hot: list[int], low: int, high: int) -> dict:
    """The upstream input document, built from the TargetSpec rather than hand-written."""
    span = f"{chain}{min(residues)}-{max(residues)}"
    conditions = {
        # One rigid group: the target's internal backbone geometry, no absolute pose.
        "C_CRDGRP": {1: [{"select": f"sel('{chain}/*/*/[{','.join(BACKBONE)}]') "
                                    "and not has_nan_coord()"}]},
        # The target's sequence, supplied deliberately rather than leaked through sidechains.
        "C_SEQ": {True: [{"select": f"sel('{chain}')"}]},
    }
    if hot:
        listed = ", ".join(str(number) for number in hot)
        conditions["C_HOT"] = {True: [{"select": f"sel('{chain}/*/[{listed}]')"}]}
    return {"binder": {"input": str(structure),
                       "contig": f"{low}-{high}, /0, {span}",
                       "conditions": conditions}}


def generated(out_dir: Path) -> list[Path]:
    return sorted(out_dir.glob("inference_samples/*/*_generated.cif"))


def describe(path: Path, target: str) -> dict:
    """Report the deposited model coordinates using the station's shared structure reader."""
    from gx_struct_math import parse_structure_file

    structure = parse_structure_file(path)
    sequences = collections.defaultdict(list)
    for chain in structure.chains.values():
        for residue in chain.residues:
            if not residue.is_non_polymer and residue.atoms:
                sequences[residue.label_asym_id or chain.chain_id].append(residue)
    designed = ((name, residues) for name, residues in sequences.items() if name != target)
    name, residues = max(designed, key=lambda pair: len(pair[1]), default=(None, ()))
    sequence = "".join(r.one_letter for r in sorted(residues, key=lambda r: r.label_seq_id))
    return {"chain": name, "length": len(residues), "sequence": sequence,
            "target_chain_length": len(sequences.get(target, ()))}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--generate", required=True, type=Path, help="The rfd4-generate entrypoint")
    ap.add_argument("--ccd-mirror", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--binder-length-min", required=True, type=int)
    ap.add_argument("--binder-length-max", required=True, type=int)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--nsteps", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--structure-lib", type=Path, help="Installed GX shared library directory")
    args = ap.parse_args()
    if args.structure_lib is not None:
        sys.path.insert(0, str(args.structure_lib))

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    opened = dt.datetime.now(dt.timezone.utc)
    os.environ["CCD_MIRROR_PATH"] = str(args.ccd_mirror.resolve())
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    chains = read_structure(args.structure)
    chain = target_chain(spec, chains)
    residues = chains[chain]
    hot, missing = hotspots(spec, chain, residues)

    requested = len(spec.get("hotspot_residues") or [])
    if requested and not hot:
        raise SystemExit(f"none of the {requested} requested hotspot(s) are present in target "
                         f"chain {chain}: {json.dumps(missing)}. Refusing rather than generating "
                         "a binder aimed at an unconditioned surface.")

    document = condition_spec(args.structure.resolve(), chain, residues, hot,
                              args.binder_length_min, args.binder_length_max)
    spec_path = out / "condition-spec.json"
    spec_path.write_text(json.dumps(document, indent=2, default=str), encoding="utf-8")

    # Offline, with the station's mirror. HF_HUB_OFFLINE keeps a missing local file a loud
    # failure instead of a download the station's switch forbids.
    env = {**os.environ,
           "HF_HUB_OFFLINE": "1",
           "NUMPY_MADVISE_HUGEPAGE": "0",
           "DATA_PATH": str(args.weights.resolve().parent.parent)}
    env.pop("PDB_MIRROR_PATH", None)

    # A short TMPDIR, and this is not housekeeping. torch's DataLoader talks to its workers
    # over Unix domain sockets, whose path is bounded by sun_path at 108 bytes, and it derives
    # that path from the temporary directory. A Job's staging directory is long by
    # construction -- session, run, job and attempt all appear in it, about 250 characters
    # here -- so the workers die at startup with "OSError: AF_UNIX path too long".
    #
    # They die silently as far as the run is concerned. The DataLoader then sits in its retry
    # loop until something kills it, which is why two earlier Jobs burned 914 and 1218 seconds
    # and were recorded only as a wall-clock kill with no exit code. Measured against that: the
    # same generation under the same CPU and filesystem constraints, started from a short path,
    # finishes in 65 seconds. Raising the wall budget would have dressed a path-length bug up
    # as a slow model.
    ipc = Path(tempfile.mkdtemp(prefix="gxrfd-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        raise SystemExit(
            f"the IPC directory {ipc} is {len(str(ipc))} characters, which leaves too little of "
            "the 108-byte AF_UNIX limit for torch's DataLoader socket names. Set "
            "GX_SHORT_TMPDIR to a short path.")
    env["TMPDIR"] = str(ipc)

    # Phase timings, because "it was slower in a Job" is not a diagnosis. Measured warm, after
    # earlier runs had the 1.74 GB checkpoint and the torch and hydra imports in page cache,
    # one replicate took 74 seconds end to end with 16 of them in sampling. A cold Job on this
    # filesystem is dominated by paging those in, so the phases are recorded and the wall
    # budget is sized for the cold case rather than the warm measurement.
    phases = {"spec_built": round((dt.datetime.now(dt.timezone.utc) - opened).total_seconds(), 1)}
    started = dt.datetime.now(dt.timezone.utc)
    log = out / "upstream-run.log"
    argv = [str(args.generate), "inference_experiment=quickstart",
            f"inputs={spec_path}", f"out_dir={out / 'rfd4'}",
            f"num_replicates={args.num_designs}",
            f"generation.args.nsteps={args.nsteps}",
            f"seed={args.seed}",
            f"hf_ckpt_path={args.weights.resolve().parent}",
            "hf_ckpt_revision=null"]
    with log.open("w", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\n\n")
        handle.flush()
        code = subprocess.call(argv, stdout=handle, stderr=subprocess.STDOUT, env=env, cwd=out)
    finished = dt.datetime.now(dt.timezone.utc)
    shutil.rmtree(ipc, ignore_errors=True)

    structures = generated(out / "rfd4")
    if code != 0 or not structures:
        raise SystemExit(f"rfd4-generate exited {code} with {len(structures)} structure(s); see "
                         f"{log.name}. No cohort is written: this method does not substitute a "
                         "placeholder for a generation that did not happen.")

    # Only a declared output reaches a Job's files/, and the upstream tree under out/rfd4 is
    # not one: declaring it would publish every intermediate it writes as a first-class
    # artifact. The generated structures are copied into the declared `structures` directory,
    # which publishes each file as structures/<name> (capabilities/manifest.py:82), so the
    # path the cohort names is one a consumer can open. Measured on 2026-11-30 before this:
    # the cohort named rfd4/inference_samples/.../*_generated.cif and the Job published only
    # the cohort and the log, so mpnn-sequence-design and rosetta-interface-filter could not
    # consume the result while the Job, the schema, plugin verify and the acceptance case all
    # reported success -- the acceptance case asserted the cohort's own account of itself.
    # The published name carries the position so that two samples from different
    # inference_samples subdirectories cannot collide, and the upstream path is kept.
    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)

    candidates = []
    for position, path in enumerate(structures):
        shape = describe(path, chain)
        published = structures_dir / f"{position:03d}-{path.name}"
        shutil.copyfile(path, published)
        candidates.append({
            "candidate_id": f"rfd4-{position:03d}",
            "chemistry": {"kind": "linear", "length": shape["length"],
                          "sequence": shape["sequence"]},
            "structure": {"path": str(published.relative_to(out)), "sha256": digest(published),
                          "upstream_path": str(path.relative_to(out)),
                          "designed_chain": shape["chain"]},
            "provenance_routes": [{"stage": "backbone_generation", "capability":
                                   "rfd4-binder-design@3", "seed": args.seed}],
            "scores": [],
            "filters": [],
        })

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"rfd4-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "rfd4-binder-design@3",
            "env_id": "gx-rfd4-proteina",
            "model_identity": {"weights_sha256": digest(args.weights),
                               "weights_path": str(args.weights)},
            "randomness": {"seed": args.seed, "pinned": True,
                           "note": "The upstream default is a random seed per run; this method "
                                   "always passes an explicit one so a cohort can be rebuilt."},
        },
        "conditioning_applied": {
            "target_chain": chain,
            "target_residue_span": [min(residues), max(residues)],
            "numbering": "the original input numbering RFD4 resolves against -- the mmCIF "
                         "label_seq_id -- read by the AtomWorks coordinate reader",
            "rigid_group_atoms": list(BACKBONE),
            "sequence_supplied_via": "C_SEQ",
            "hotspots_conditioned": hot,
            "hotspots_not_found": missing,
            "identity_leak_avoided": "Rigid-group conditioning is restricted to backbone atom "
                                     "names, because RFD4's atom37 slots fingerprint the amino "
                                     "acid and any sidechain atom would also fix that residue's "
                                     "identity.",
            "contig": document["binder"]["contig"],
        },
        "candidates": candidates,
        "denominators": {
            "generated": len(structures),
            "distinct_entities": len({candidate["chemistry"]["sequence"]
                                      for candidate in candidates}),
            "evaluated": 0,
            "passed": 0,
            # Hotspot counts live here as integers, not only as lists under
            # conditioning_applied, so a registered metric can read one by pointer and so the
            # requested and honoured counts are comparable without parsing prose.
            "hotspots_requested": requested,
            "hotspots_conditioned": len(hot),
            "hotspots_not_found": len(missing),
            "stage_counts": {"requested": args.num_designs, "written": len(structures)},
        },
        "limitations": "Backbones with a sampled sequence, not a finished design: no interface "
                       "score, no orthogonal refold, and no sequence design by a method other "
                       "than the generator itself.",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 1),
                   "phase_seconds": {**phases,
                                     "upstream": round((finished - started).total_seconds(), 1)},
                   "note": "A warm run spends most of its time sampling; a cold one spends it "
                           "paging in the checkpoint and the imports. The phases are recorded "
                           "so a slow Job can be diagnosed instead of guessed at."},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n",
                                               encoding="utf-8")
    print(json.dumps({"generated": len(structures), "hotspots_conditioned": len(hot),
                      "hotspots_not_found": len(missing),
                      "wall_seconds": cohort["timing"]["wall_seconds"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
