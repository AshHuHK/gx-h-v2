#!/usr/bin/env python
"""Score and filter a designed protein interface with BindCraft's own Rosetta scorer.

Nothing here reimplements an interface metric. The scorer is upstream's
``functions/pyrosetta_utils.score_interface`` and the thresholds are read from upstream's
``settings_filters/*.json`` at run time, so the station's criterion and the published one
cannot drift apart into two tables that disagree.

Four things in here exist because each is silent when it goes wrong.

The interface is hardcoded upstream. ``score_interface`` sets ``interface = "A_B"``, so it
scores chain A against chain B whatever the caller passes as ``binder_chain``. A complex
whose target and binder are not literally A and B would be scored across the wrong pair and
return plausible numbers for an interface nobody asked about. This script therefore writes a
working copy with the TargetSpec's target chain relabelled A and its binder chain B, and
records the mapping next to the scores.

The thresholds are calibrated on relaxed structures. BindCraft scores after relax, and the
difference is not cosmetic: on the control complex, ``interface_dG`` read -6.85 before relax
and -71.29 after, a factor of ten, and ``interface_sc`` 0.66 against 0.73. A design sitting
near a cutoff flips. So relax is part of the protocol, not an option, and both readings are
reported so the sensitivity stays visible instead of being asserted.

DAlphaBall needs a library it cannot find. ``DAlphaBall.gcc`` links ``libgfortran.so.5``,
which is absent from the default loader path. When it fails to launch, Rosetta does not
stop: it reads the failed helper's output as a nan at index 18446744073709551488, an
unsigned underflow, and dies inside ``BuriedUnsatHbonds`` with a message that looks like a
structure problem. The helper's library path is supplied explicitly, and its absence is
checked up front rather than diagnosed from that error.

An unevaluated candidate is not a passing candidate. If scoring fails, the record says so
and counts as evaluated-and-not-passed; it never silently drops out of the denominator.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

BACKBONE_ORDER = ("A", "B")


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def chains_of(path: Path) -> dict[str, list[int]]:
    """Author chain -> residue numbers, reading mmCIF by field name and PDB by column."""
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    seen: dict[str, dict[int, None]] = collections.defaultdict(dict)
    if path.suffix.lower() in (".cif", ".mmcif"):
        fields = [line.strip()[len("_atom_site."):] for line in text
                  if line.strip().startswith("_atom_site.")]
        index = {name: position for position, name in enumerate(fields)}
        chain = index.get("auth_asym_id", index.get("label_asym_id"))
        number = index.get("auth_seq_id", index.get("label_seq_id"))
        if chain is None or number is None:
            raise SystemExit(f"{path.name}: atom_site loop lacks chain or residue fields")
        for line in text:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            row = line.split()
            if len(row) <= max(chain, number):
                continue
            try:
                seen[row[chain]][int(row[number])] = None
            except ValueError:
                continue
    else:
        for line in text:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            try:
                seen[line[21].strip() or "A"][int(line[22:26])] = None
            except ValueError:
                continue
    return {name: sorted(numbers) for name, numbers in seen.items()}


def roles(spec: dict, present: dict[str, list[int]]) -> tuple[str, str]:
    """The target chain and the binder chain, refusing anything ambiguous.

    The binder is the chain the TargetSpec marks as designed. When the spec says nothing, a
    two-chain complex is read as target-then-binder only if the spec named the target, so a
    silent guess across an unlabelled pair is never made.
    """
    target = [entity.get("chain") for entity in spec.get("entities") or []
              if entity.get("role") in ("target", "receptor", "scaffold")]
    binder = [entity.get("chain") for entity in spec.get("entities") or []
              if entity.get("role") in ("binder", "design", "designed", "ligand_protein")]
    target = [name for name in target if name in present]
    binder = [name for name in binder if name in present]
    if len(target) == 1 and len(binder) == 1:
        return target[0], binder[0]
    if len(target) == 1 and not binder:
        rest = [name for name in sorted(present) if name != target[0]]
        if len(rest) == 1:
            return target[0], rest[0]
        raise SystemExit(f"the TargetSpec names target chain {target[0]} and the complex has "
                         f"{sorted(present)}; name the designed chain with entities[].role "
                         "so the interface is not guessed")
    raise SystemExit(f"cannot tell which chain is the target and which is the designed binder: "
                     f"spec targets {target or 'none'}, designed {binder or 'none'}, complex has "
                     f"{sorted(present)}. Upstream scores a hardcoded A_B pair, so this must be "
                     "unambiguous before anything is scored.")


def relabelled(source: Path, target: str, binder: str, out: Path) -> Path:
    """A PDB whose target chain is A and designed chain B, as upstream's scorer assumes.

    Written through PyRosetta so the atom records are exactly what the scorer would read.
    """
    import pyrosetta as pr
    pose = pr.pose_from_file(str(source))
    info = pose.pdb_info()
    mapping = {target: "A", binder: "B"}
    for residue in range(1, pose.total_residue() + 1):
        current = info.chain(residue)
        if current in mapping:
            info.chain(residue, mapping[current])
    pose.pdb_info(info)
    written = out / "complex-AB.pdb"
    pose.dump_pdb(str(written))
    return written


def thresholds(path: Path) -> dict[str, dict]:
    """Upstream's published filter set, keyed by the metric this script reports.

    Only the structure-derived entries are taken. The folding-model confidences in the same
    file (pLDDT, pTM, pAE) are not computed here, and a filter nobody evaluates must not be
    reported as satisfied.
    """
    document = json.loads(path.read_text(encoding="utf-8"))
    wanted = {
        "binder_score": "Average_Binder_Energy_Score",
        "surface_hydrophobicity": "Average_Surface_Hydrophobicity",
        "interface_sc": "Average_ShapeComplementarity",
        "interface_dG": "Average_dG",
        "interface_dSASA": "Average_dSASA",
        "interface_nres": "Average_n_InterfaceResidues",
        "interface_interface_hbonds": "Average_n_InterfaceHbonds",
        "interface_delta_unsat_hbonds": "Average_n_InterfaceUnsatHbonds",
    }
    out = {}
    for metric, key in wanted.items():
        entry = document.get(key)
        if not isinstance(entry, dict) or entry.get("threshold") is None:
            continue
        out[metric] = {"threshold": entry["threshold"], "higher_is_better": bool(entry["higher"]),
                       "upstream_key": key}
    if not out:
        raise SystemExit(f"{path}: no structure-derived threshold carried a value; refusing to "
                         "report a filter verdict with an empty criterion")
    return out


def verdict(scores: dict, rules: dict[str, dict]) -> tuple[list[dict], bool]:
    checks = []
    for metric, rule in sorted(rules.items()):
        value = scores.get(metric)
        if not isinstance(value, (int, float)):
            checks.append({"metric": metric, "value": None, "threshold": rule["threshold"],
                           "higher_is_better": rule["higher_is_better"], "passed": False,
                           "why": "not reported by the scorer, so it cannot be satisfied"})
            continue
        passed = (value >= rule["threshold"] if rule["higher_is_better"]
                  else value <= rule["threshold"])
        checks.append({"metric": metric, "value": value, "threshold": rule["threshold"],
                       "higher_is_better": rule["higher_is_better"], "passed": bool(passed),
                       "upstream_key": rule["upstream_key"]})
    return checks, all(check["passed"] for check in checks)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--bindcraft", required=True, type=Path, help="BindCraft mount root")
    ap.add_argument("--library-path", required=True, type=Path,
                    help="Directory holding libgfortran.so.5 for DAlphaBall")
    ap.add_argument("--filter-set", required=True)
    ap.add_argument("--relax-repeats", required=True, type=int)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))

    dalphaball = args.bindcraft / "functions/DAlphaBall.gcc"
    filters_path = args.bindcraft / "settings_filters" / f"{args.filter_set}_filters.json"
    for needed in (dalphaball, filters_path, args.bindcraft / "functions/pyrosetta_utils.py"):
        if not needed.exists():
            raise SystemExit(f"required upstream file is missing: {needed}")

    # Supply the helper's library before Rosetta ever calls it. Checked rather than assumed:
    # a DAlphaBall that cannot launch does not stop the run, it feeds Rosetta garbage.
    library = args.library_path.resolve()
    if not (library / "libgfortran.so.5").exists():
        raise SystemExit(f"{library} does not hold libgfortran.so.5, which DAlphaBall.gcc "
                         "links; without it Rosetta dies inside BuriedUnsatHbonds reading an "
                         "unsigned-underflow index that looks like a structure fault")
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(
        [str(library)] + ([os.environ["LD_LIBRARY_PATH"]] if os.environ.get("LD_LIBRARY_PATH") else []))
    probe = subprocess.run([str(dalphaball)], capture_output=True, text=True, timeout=120)
    if "shared libraries" in (probe.stderr or ""):
        raise SystemExit(f"DAlphaBall.gcc still cannot load its libraries: {probe.stderr.strip()}")

    import pyrosetta as pr
    # Upstream's exact flags. beta_nov16 changes the score function and dalphaball enables
    # packstat, so the thresholds only mean what they were calibrated to mean under these.
    pr.init(f"-ignore_unrecognized_res -ignore_zero_occupancy -mute all "
            f"-holes:dalphaball {dalphaball} -corrections::beta_nov16 true "
            f"-relax:default_repeats {args.relax_repeats}")
    sys.path.insert(0, str(args.bindcraft))
    from functions.pyrosetta_utils import score_interface

    present = chains_of(args.structure)
    target_chain, binder_chain = roles(spec, present)
    working = relabelled(args.structure, target_chain, binder_chain, out)

    raw_scores, raw_aa, raw_ids = score_interface(str(working), binder_chain="B")

    from pyrosetta.rosetta.protocols.relax import FastRelax
    pose = pr.pose_from_pdb(str(working))
    scorefxn = pr.get_fa_scorefxn()
    before = float(scorefxn(pose))
    relax = FastRelax()
    relax.set_scorefxn(scorefxn)
    relax.apply(pose)
    after = float(scorefxn(pose))
    relaxed_path = out / "complex-AB-relaxed.pdb"
    pose.dump_pdb(str(relaxed_path))

    scores, interface_aa, interface_ids = score_interface(str(relaxed_path), binder_chain="B")
    rules = thresholds(filters_path)
    checks, passed = verdict(scores, rules)
    finished = dt.datetime.now(dt.timezone.utc)

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"rosetta-filter-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "rosetta-interface-filter@1",
            "env_id": "gx-rosetta-mcp",
            "model_identity": {
                "scorer": "BindCraft functions/pyrosetta_utils.score_interface",
                "scorer_sha256": digest(args.bindcraft / "functions/pyrosetta_utils.py"),
                "filter_set": filters_path.name,
                "filter_set_sha256": digest(filters_path),
                "rosetta_flags": "-ignore_unrecognized_res -ignore_zero_occupancy -mute all "
                                 f"-holes:dalphaball <mount> -corrections::beta_nov16 true "
                                 f"-relax:default_repeats {args.relax_repeats}",
            },
            "randomness": {"seed": None, "pinned": False,
                           "note": "FastRelax is stochastic and upstream pins no seed here; "
                                   "repeat readings differ and a near-threshold verdict should "
                                   "not be treated as reproducible to the last digit."},
        },
        "candidates": [{
            "candidate_id": "complex-000",
            "chemistry": {"kind": "complex",
                          "length": sum(len(v) for v in present.values())},
            "structure": {"path": relaxed_path.name, "sha256": digest(relaxed_path),
                          "input_sha256": digest(args.structure)},
            "provenance_routes": [{"stage": "interface_scoring",
                                   "capability": "rosetta-interface-filter@1"}],
            "scores": [{"metric": name, "value": value, "stage": "relaxed"}
                       for name, value in sorted(scores.items())
                       if isinstance(value, (int, float))],
            "filters": checks,
        }],
        "scoring_protocol": {
            "chain_mapping": {"target": f"{target_chain} -> A", "binder": f"{binder_chain} -> B"},
            "why_relabelled": "upstream score_interface sets interface = 'A_B' regardless of "
                              "its binder_chain argument, so a complex not already labelled "
                              "A and B would be scored across the wrong pair",
            "relax": {"applied": True, "repeats": args.relax_repeats,
                      "total_score_before": round(before, 2),
                      "total_score_after": round(after, 2)},
            "threshold_calibration": "The published thresholds are calibrated on relaxed "
                                     "structures. Measured on the control complex: "
                                     "interface_dG -6.85 raw against -71.29 relaxed, and "
                                     "interface_sc 0.66 against 0.73. A design near a cutoff "
                                     "flips, so the verdict is taken on the relaxed reading "
                                     "and the raw reading is reported beside it.",
            "scores_raw": {name: value for name, value in sorted(raw_scores.items())},
            "interface_residues": interface_ids,
            "interface_residues_raw": raw_ids,
            "interface_amino_acids": {str(k): v for k, v in (interface_aa or {}).items()},
        },
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if passed else 0,
            "filters_applied": len(checks),
            "filters_passed": sum(1 for check in checks if check["passed"]),
            "stage_counts": {"scored": 1, "relaxed": 1},
        },
        "limitations": "Structure-derived interface metrics only. The folding-model "
                       "confidences in the same upstream filter file (pLDDT, pTM, pAE) are not "
                       "computed here and are not reported as satisfied: an orthogonal refold "
                       "is a separate capability. A passing verdict is a geometry and energy "
                       "verdict on one relaxed model, not evidence of binding.",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 1)},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n",
                                               encoding="utf-8")
    print(json.dumps({"passed": passed, "filters_applied": len(checks),
                      "filters_passed": cohort["denominators"]["filters_passed"],
                      "interface_dG": scores.get("interface_dG"),
                      "interface_sc": scores.get("interface_sc"),
                      "wall_seconds": cohort["timing"]["wall_seconds"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
