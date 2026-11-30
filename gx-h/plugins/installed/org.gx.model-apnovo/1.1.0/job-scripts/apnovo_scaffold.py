#!/usr/bin/env python
"""Scaffold a protein around a catalytic motif with AP.Novo, and check the motif landed.

AP.Novo builds a protein around a bare active site: upstream's kemp benchmark input is three
residues, a Glu/Ser dyad on one chain and a transition-state analogue on another, and the
model generates the enzyme around it.

Two measured hazards shape this script, and the second is the reason it exists at all.

The entry script and the library can come from different trees. This host carries two copies
of AP.Novo. The editable install resolves ``alphaprotein_novo`` to
``code/alphaprotein-novo/src`` (1303-line ``structure_utils``, dated 2026-10-06), while
``GX-harness/external/scientific/alphaprotein-novo`` holds a newer one (1347 lines,
2026-11-03) that each tree's own ``run_generator.py`` sits beside. Running the newer entry
against the older library sampled a full design and then died writing it, on
``structure_utils.add_license_and_terms_of_use_header`` missing. A process runs the code it
imported, not the code you are reading, so this script asserts both come from one tree before
it starts.

A motif can land in the wrong place silently. ``is_author_naming`` decides whether the motif
indices are author numbering or internal, and ``motif_spec.with_internal_naming`` only
converts when it is true -- against a structure built through ``generate_bioassembly()``, so
the mapping is assembly-dependent. Pass author numbers with the flag false and the indices are
read as internal positions: the catalytic residues are placed somewhere else and the run still
succeeds. For an enzyme that is the whole result, and nothing in the output says so.

So the motif is verified, not assumed. Upstream writes a ``*_motif.cif`` that is poly-alanine
except at the motif positions, which carry their real identities and sidechains. This script
reads it back, confirms every declared catalytic residue is present with its expected identity
and its expected sidechain atoms, and checks the scaffold segment lengths against the ranges
the motif string declares. A design whose motif did not land is reported as such and is never
counted as a candidate.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import shutil
import subprocess

# Sidechain atoms that prove an identity rather than a placeholder. Poly-alanine carries
# N, CA, C, CB and O, so CB alone proves nothing.
IDENTIFYING = {
    "GLU": ("CG", "CD", "OE1", "OE2"), "ASP": ("CG", "OD1", "OD2"),
    "SER": ("OG",), "THR": ("OG1",), "CYS": ("SG",), "LYS": ("CD", "CE", "NZ"),
    "ARG": ("CD", "NE", "CZ"), "HIS": ("CG", "ND1", "CE1", "NE2"),
    "TYR": ("CG", "CZ", "OH"), "ASN": ("CG", "OD1", "ND2"), "GLN": ("CD", "OE1", "NE2"),
    "TRP": ("CG", "CD1", "NE1"), "MET": ("CG", "SD", "CE"), "PHE": ("CG", "CZ"),
}


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def residues_with_atoms(path: Path) -> dict[tuple[str, int], tuple[str, set[str]]]:
    """(chain, author number) -> (residue name, atom names), read by field name."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    fields = [line.strip()[len("_atom_site."):] for line in lines
              if line.strip().startswith("_atom_site.")]
    if not fields:
        raise SystemExit(f"{path.name}: no _atom_site loop")
    index = {name: position for position, name in enumerate(fields)}
    chain_key = index.get("auth_asym_id", index.get("label_asym_id"))
    seq_key = index.get("auth_seq_id", index.get("label_seq_id"))
    out: dict[tuple[str, int], tuple[str, set[str]]] = {}
    for line in lines:
        if not line.startswith(("ATOM", "HETATM")):
            continue
        row = line.split()
        if len(row) <= max(index.values()):
            continue
        try:
            number = int(row[seq_key])
        except ValueError:
            continue
        key = (row[chain_key], number)
        name, atoms = out.get(key, (row[index["label_comp_id"]], set()))
        atoms.add(row[index["label_atom_id"]])
        out[key] = (name, atoms)
    return out


def declared_motif(spec: dict) -> list[dict]:
    """Catalytic residues from the TargetSpec, which carries author numbering."""
    site = (spec.get("design_constraints") or {}).get("catalytic_site")
    if not isinstance(site, list) or not site:
        raise SystemExit("design_constraints.catalytic_site must list the catalytic residues, "
                         "each with chain, residue_name and residue_number in the input "
                         "structure's author numbering")
    out = []
    for entry in site:
        if not isinstance(entry, dict):
            raise SystemExit("each catalytic_site entry must be an object")
        for field in ("chain", "residue_name", "residue_number"):
            if field not in entry:
                raise SystemExit(f"catalytic_site entry is missing {field}: {entry}")
        if not isinstance(entry["residue_number"], int) or isinstance(entry["residue_number"], bool):
            raise SystemExit(f"catalytic_site residue_number must be an integer: {entry}")
        out.append(dict(entry))
    return out


def segment_ranges(motif_str: str) -> list[tuple[int, int]]:
    """The scaffold segment ranges a motif string declares, e.g. 10-100 and 2-80."""
    tail = motif_str.split("|", 1)[1] if "|" in motif_str else motif_str
    tail = tail.split("/", 1)[0]
    ranges = []
    for piece in tail.split(","):
        piece = piece.strip()
        match = re.fullmatch(r"(\d+)-(\d+)", piece)
        if match:
            ranges.append((int(match.group(1)), int(match.group(2))))
    return ranges


def verify_motif(motif_cif: Path, declared: list[dict], motif_str: str) -> dict:
    """Did the catalytic residues land, with their identities, in a consistent layout?

    Upstream's motif file is poly-alanine except at the motif positions, so a residue that
    carries its own identifying sidechain atoms is a placed motif residue and an alanine is
    not. Identity is checked by atom names rather than by the residue label alone, because a
    label with no sidechain is a placeholder wearing a name.
    """
    present = residues_with_atoms(motif_cif)
    placed = []
    for key, (name, atoms) in sorted(present.items()):
        wanted = IDENTIFYING.get(name)
        if wanted and set(wanted) <= atoms:
            placed.append({"chain": key[0], "residue_number": key[1], "residue_name": name,
                           "atoms": sorted(atoms)})

    wanted_names = collections.Counter(entry["residue_name"] for entry in declared)
    placed_names = collections.Counter(entry["residue_name"] for entry in placed)
    missing = {name: wanted_names[name] - placed_names.get(name, 0)
               for name in wanted_names if placed_names.get(name, 0) < wanted_names[name]}

    # Segment layout: the positions the motif landed on partition the chain, and each
    # scaffold run must fall inside the range the motif string declared for it.
    chain_lengths = collections.Counter(key[0] for key in present)
    design_chain = max(chain_lengths, key=lambda name: chain_lengths[name]) if chain_lengths else None
    positions = sorted(entry["residue_number"] for entry in placed
                       if entry["chain"] == design_chain)
    declared_ranges = segment_ranges(motif_str)
    segments, cursor = [], 0
    for position in positions:
        segments.append(position - 1 - cursor)
        cursor = position
    segments.append(chain_lengths.get(design_chain, 0) - cursor)
    layout_ok = (len(segments) == len(declared_ranges)
                 and all(low <= length <= high
                         for length, (low, high) in zip(segments, declared_ranges)))

    return {
        "placed": placed,
        "declared": declared,
        "missing_identities": missing,
        "design_chain": design_chain,
        "design_length": chain_lengths.get(design_chain, 0),
        "scaffold_segments": segments,
        "declared_segment_ranges": [list(r) for r in declared_ranges],
        "layout_consistent": bool(layout_ok),
        "motif_landed": not missing and bool(placed),
        "why": ("every declared catalytic identity is present with its own sidechain atoms"
                if not missing else
                f"catalytic identities not found in the motif output: {missing}. The motif did "
                "not land where it was asked to, which for an enzyme is the whole result; "
                "is_author_naming is the usual cause."),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path, help="The catalytic site input")
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--source-tree", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path, help="Directory holding the .bin.zst")
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--num-sampling-steps", required=True, type=int)
    ap.add_argument("--seed-start", required=True, type=int)
    ap.add_argument("--seq-length-min", required=True, type=int)
    ap.add_argument("--seq-length-max", required=True, type=int)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    (out / "designs").mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    declared = declared_motif(spec)

    tree = args.source_tree.resolve()
    entry = tree / "run_generator.py"
    if not entry.is_file():
        raise SystemExit(f"no run_generator.py in {tree}")
    if not (args.weights / "generator.bin.zst").is_file():
        raise SystemExit(f"{args.weights} does not hold generator.bin.zst. The weights stay "
                         "zstd-packed: run_generator reads .bin.zst and streams it through "
                         "zstandard, so an unpacked file is not what it looks for.")


    # A short TMPDIR for the child, and this is not housekeeping. torch's DataLoader talks to
    # its workers over Unix domain sockets bounded by sun_path at 108 bytes and derives that
    # path from the temporary directory. A Job's staging directory is long by construction --
    # session, run, job and attempt all appear in it, about 250 characters -- so the workers
    # die at startup with "OSError: AF_UNIX path too long". They die silently as far as the run
    # is concerned: the DataLoader then retries until something kills it, which cost two RFD4
    # Jobs 914 and 1218 seconds recorded only as a wall-clock kill with no exit code. Measured
    # against that, the same work started from a short path finished in 65 seconds.
    ipc = Path(tempfile.mkdtemp(prefix="gxapn-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        raise SystemExit(
            f"the IPC directory {ipc} is {len(str(ipc))} characters, leaving too little of the "
            "108-byte AF_UNIX limit for torch's DataLoader socket names. Set GX_SHORT_TMPDIR.")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(tree / "src")] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []))}

    # Both halves from one tree, asserted before sampling rather than discovered after it.
    probe = subprocess.run(
        [os.environ.get("GX_APNOVO_PYTHON", "python"), "-c",
         "import alphaprotein_novo,pathlib;"
         "from alphaprotein_novo.data import structure_utils as s;"
         "print(pathlib.Path(alphaprotein_novo.__file__).parents[1]);"
         "print(hasattr(s,'add_license_and_terms_of_use_header'))"],
        capture_output=True, text=True, env=env, timeout=900)
    lines = (probe.stdout or "").split()
    if probe.returncode or len(lines) < 2:
        raise SystemExit(f"could not probe the AP.Novo library: {probe.stderr[-400:]}")
    resolved, has_header = Path(lines[0]), lines[1] == "True"
    if resolved != tree / "src":
        raise SystemExit(
            f"the library resolves to {resolved} but the entry script is in {tree}. This host "
            "carries two copies of AP.Novo and running one's entry against the other's library "
            "samples a full design and then fails writing it. Refusing to start.")
    if not has_header:
        raise SystemExit(f"{resolved} has no add_license_and_terms_of_use_header, so the model's "
                         "output terms of use cannot be attached to what it writes")

    manifest = {
        "defaults": {"num_designs": args.num_designs, "seed_start": args.seed_start,
                     "num_sampling_steps": args.num_sampling_steps},
        "designs": [{
            "name": spec.get("target_id") or "design",
            "output_prefix": "design",
            "description": f"GX {spec.get('target_id') or 'design'}",
            "input_file": str(args.structure.resolve()),
            "motif_str": (spec.get("design_constraints") or {}).get("motif_str")
                         or _motif_string(declared, args.seq_length_min, args.seq_length_max),
            "motif_atoms": (spec.get("design_constraints") or {}).get("motif_atoms", ""),
            "seq_length": f"{args.seq_length_min}-{args.seq_length_max}",
            # The TargetSpec carries author numbering, so the flag must be true: with it
            # false the indices are read as internal positions and the catalytic residues
            # are placed somewhere else while the run still succeeds.
            "is_author_naming": True,
        }],
    }
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    env["TMPDIR"] = str(ipc)
    env["NUMPY_MADVISE_HUGEPAGE"] = "0"

    log = out / "upstream-run.log"
    argv = [os.environ.get("GX_APNOVO_PYTHON", "python"), "-u", str(entry),
            "--manifest", str(manifest_path), "--model_dir", str(args.weights.resolve()),
            "--output_dir", str(out / "designs")]
    with log.open("w", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\n\n")
        handle.flush()
        code = subprocess.call(argv, stdout=handle, stderr=subprocess.STDOUT, env=env, cwd=tree)
    finished = dt.datetime.now(dt.timezone.utc)

    structures = sorted((out / "designs").glob("*.cif"))
    structures = [path for path in structures if not path.name.endswith("_motif.cif")]
    motifs = sorted((out / "designs").glob("*_motif.cif"))
    if code != 0 or not structures:
        raise SystemExit(f"run_generator exited {code} with {len(structures)} structure(s); see "
                         f"{log.name}. No cohort is written.")

    candidates, rejected = [], []
    for position, path in enumerate(structures):
        motif_cif = path.with_name(path.stem + "_motif.cif")
        if not motif_cif.is_file():
            rejected.append({"structure": path.name,
                             "why": "no motif output, so the placement cannot be verified and "
                                    "is not assumed"})
            continue
        check = verify_motif(motif_cif, declared, manifest["designs"][0]["motif_str"])
        record = {
            "candidate_id": f"apnovo-{position:03d}",
            "chemistry": {"kind": "linear", "length": check["design_length"]},
            "structure": {"path": str(path.relative_to(out)), "sha256": digest(path),
                          "motif_path": str(motif_cif.relative_to(out))},
            "motif_verification": check,
            "provenance_routes": [{"stage": "motif_scaffolding",
                                   "capability": "apnovo-motif-scaffold@2",
                                   "seed": args.seed_start + position}],
            "scores": [], "filters": [
                {"metric": "motif_landed", "passed": check["motif_landed"], "why": check["why"]},
                {"metric": "segment_layout_consistent", "passed": check["layout_consistent"],
                 "why": f"segments {check['scaffold_segments']} against declared ranges "
                        f"{check['declared_segment_ranges']}"}],
        }
        (candidates if check["motif_landed"] else rejected).append(
            record if check["motif_landed"] else
            {"structure": path.name, "why": check["why"], "verification": check})

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"apnovo-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "apnovo-motif-scaffold@2", "env_id": "alphaprotein_novo",
            "model_identity": {
                "source_tree": str(tree), "library_resolved_to": str(resolved),
                "weights": str((args.weights / "generator.bin.zst").resolve()),
                "weights_sha256": digest(args.weights / "generator.bin.zst"),
                "weights_load_mode": "NATIVE_FORMAT, zstd-packed; run_generator streams it "
                                     "through zstandard and never wants it unpacked",
            },
            "randomness": {"seed": args.seed_start, "pinned": True,
                           "note": "seed_start is passed explicitly; design n uses "
                                   "seed_start + n."},
        },
        "conditioning_applied": {
            "catalytic_site": declared,
            "motif_str": manifest["designs"][0]["motif_str"],
            "motif_atoms": manifest["designs"][0]["motif_atoms"],
            "is_author_naming": True,
            "why_author_naming": "The TargetSpec carries author numbering. "
                                 "motif_spec.with_internal_naming only converts when this flag "
                                 "is true, against a structure built through "
                                 "generate_bioassembly, so the mapping is assembly-dependent. "
                                 "With the flag false, author numbers are read as internal "
                                 "positions and the catalytic residues are placed elsewhere "
                                 "while the run still succeeds.",
            "seq_length": f"{args.seq_length_min}-{args.seq_length_max}",
        },
        "candidates": candidates,
        "rejected": rejected,
        "denominators": {
            "generated": len(structures),
            "distinct_entities": len(candidates),
            "evaluated": len(structures),
            "passed": len(candidates),
            "motif_verification_failed": len(rejected),
            "stage_counts": {"requested": args.num_designs, "written": len(structures),
                             "sampling_steps": args.num_sampling_steps},
        },
        "limitations": "Backbone scaffolding with a sampled sequence, not a finished enzyme: no "
                       "folding check, no catalytic geometry scoring beyond the motif's "
                       "presence, and no activity claim. Sequence quality tracks "
                       "num_sampling_steps; upstream's benchmarks use 1000, and a short run "
                       "produces a compositionally skewed sequence that should not be read as a "
                       "design. The resequence, folding and evaluation stages of upstream's "
                       "manifest are separate entrypoints and are not run here.",
        "output_terms": "AP.Novo attaches Google DeepMind's Output Terms of Use to every "
                        "structure and sequence it writes. Those headers are preserved in the "
                        "artifacts and govern their use.",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 1)},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n",
                                               encoding="utf-8")
    print(json.dumps({"generated": len(structures), "motif_verified": len(candidates),
                      "motif_failed": len(rejected),
                      "wall_seconds": cohort["timing"]["wall_seconds"]}, indent=2))
    return 0


def _motif_string(declared: list[dict], low: int, high: int) -> str:
    """A motif string from the declared site, when the spec did not supply one.

    Built in upstream's grammar: the motif residues, then a scaffold layout with one
    placeholder per motif residue. The ranges are deliberately wide, because narrowing them
    is a modelling decision the caller should make explicitly in design_constraints.motif_str.
    """
    heads = ",".join(f"{entry['chain']}{entry['residue_number']}" for entry in declared)
    runs = ["10-" + str(max(10, high))]
    for _ in declared:
        runs.extend(["{}", "2-" + str(max(2, high))])
    runs[-1] = "10-" + str(max(10, high))
    return f"{heads}|{','.join(runs)}"


if __name__ == "__main__":
    raise SystemExit(main())
