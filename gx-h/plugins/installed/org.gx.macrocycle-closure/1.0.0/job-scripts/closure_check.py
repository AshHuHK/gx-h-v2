#!/usr/bin/env python
"""Decide whether a claimed macrocycle is actually chemically closed.

Why this capability exists, in one measured example. This station's archived cyclic-design
run recorded, in its own words:

    Seed0 terminal C-N 0.9941559233842545 angstrom; unvalidated_geometry,
    needs_physical_assessment true, chemically_closed_molecule_validated false

0.994 A is not a peptide bond. Measured in upstream's own head-to-tail macrocycle fixture,
the closing C-N is 1.346 A, so the generated structure sat 0.35 A short of a bond: a clash,
not a cycle. The archive was honest about it, but nothing in the pipeline could decide the
question, so "a cyclic peptide was requested" and "a cyclic peptide was produced" were one
step apart with no instrument between them. This is that instrument.

The three closure chemistries and their endpoints come from upstream's own test matrix
(``tests/pipeline/test_canonical_polymer_ordering.py``), which is also where the flag for
whether a closure is a backbone linkage comes from. Nothing here invents a chemistry.

The reference distances are measured, not asserted: each is read off upstream's known-closed
fixture for that chemistry. The validator re-measures all three fixtures on every run and
refuses to report a verdict if any of them fails its own criterion, because a criterion that
rejects a real closed macrocycle is broken, and a broken criterion that only ever sees
designs would pass silently as "nothing is closed".
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import json
import math
from pathlib import Path

# chemistry -> (atom on the upstream residue, atom on the downstream residue, backbone linkage,
#               reference distance measured from upstream's fixture, that fixture's name)
CHEMISTRIES = {
    "head_tail": {"atoms": ("C", "N"), "backbone_linkage": True,
                  "reference_angstrom": 1.346, "control": "cpsea_head_tail_4djs.cif.gz",
                  "control_endpoints": (("THR", 183), ("ASN", 179))},
    "disulfide": {"atoms": ("SG", "SG"), "backbone_linkage": False,
                  "reference_angstrom": 2.030, "control": "cpsea_disulfide_7bob.cif.gz",
                  "control_endpoints": (("CYS", 118), ("CYS", 123))},
    "isopeptide": {"atoms": ("NZ", "CG"), "backbone_linkage": False,
                   "reference_angstrom": 1.350, "control": "cpsea_isopeptide_6rlv.cif.gz",
                   "control_endpoints": (("LYS", 899), ("ASP", 903))},
}

# A covalent single bond modelled by a generative method may sit off the ideal length, but
# not by much. 0.15 A accepts the spread seen across the three controls and still rejects the
# archived 0.994 A C-N by a wide margin: that reading is 0.35 A short, more than twice this.
TOLERANCE_ANGSTROM = 0.15


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def _open(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", errors="replace")
    return path.open("rt", errors="replace")


def atoms_by_residue(path: Path) -> dict[tuple[str, str, int], dict[str, tuple]]:
    """(chain, residue name, author number) -> atom name -> coordinate.

    mmCIF is read by field name. A positional read of an atom_site loop returns coordinates
    where a residue name was expected, and the wrong atom pair still yields a plausible
    distance, so the verdict would be confident and wrong.
    """
    with _open(path) as handle:
        lines = handle.read().splitlines()
    out: dict[tuple[str, str, int], dict[str, tuple]] = collections.defaultdict(dict)
    if path.name.endswith((".cif", ".cif.gz", ".mmcif", ".mmcif.gz")):
        fields = [line.strip()[len("_atom_site."):] for line in lines
                  if line.strip().startswith("_atom_site.")]
        if not fields:
            raise SystemExit(f"{path.name}: no _atom_site loop")
        index = {name: position for position, name in enumerate(fields)}
        need = ("label_comp_id", "label_atom_id", "Cartn_x", "Cartn_y", "Cartn_z")
        missing = [name for name in need if name not in index]
        if missing:
            raise SystemExit(f"{path.name}: atom_site loop lacks {missing}")
        chain_key = index.get("auth_asym_id", index.get("label_asym_id"))
        seq_key = index.get("auth_seq_id", index.get("label_seq_id"))
        for line in lines:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            row = line.split()
            if len(row) <= max(index.values()):
                continue
            try:
                number = int(row[seq_key])
                point = (float(row[index["Cartn_x"]]), float(row[index["Cartn_y"]]),
                         float(row[index["Cartn_z"]]))
            except (ValueError, TypeError):
                continue
            key = (row[chain_key] if chain_key is not None else "A",
                   row[index["label_comp_id"]], number)
            out[key][row[index["label_atom_id"]]] = point
    else:
        for line in lines:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            try:
                number = int(line[22:26])
                point = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
            except ValueError:
                continue
            out[(line[21].strip() or "A", line[17:20].strip(), number)][line[12:16].strip()] = point
    if not out:
        raise SystemExit(f"{path.name}: no atoms parsed")
    return dict(out)


def measure(residues: dict, upstream: tuple, downstream: tuple, atoms: tuple) -> dict:
    """The named atom pair's separation, or why it could not be measured."""
    def find(target):
        matches = [key for key in residues if (key[1], key[2]) == target]
        if len(matches) == 1:
            return residues[matches[0]], matches[0]
        return None, matches

    first, first_key = find(upstream)
    second, second_key = find(downstream)
    if first is None or second is None:
        return {"measured": None, "why": f"endpoint not uniquely present: "
                                         f"{upstream}->{first_key}, {downstream}->{second_key}"}
    a, b = first.get(atoms[0]), second.get(atoms[1])
    if a is None or b is None:
        return {"measured": None,
                "why": f"atom {atoms[0]} on {upstream} or {atoms[1]} on {downstream} is absent, "
                       "so the closure cannot be measured and is not assumed"}
    return {"measured": round(math.dist(a, b), 4)}


def judge(measured: float | None, reference: float) -> dict:
    if measured is None:
        return {"closed": False, "deviation_angstrom": None,
                "why": "not measurable; an unmeasured closure is never reported as closed"}
    deviation = round(abs(measured - reference), 4)
    return {"closed": deviation <= TOLERANCE_ANGSTROM, "deviation_angstrom": deviation,
            "why": (f"within {TOLERANCE_ANGSTROM} A of the {reference} A reference"
                    if deviation <= TOLERANCE_ANGSTROM else
                    f"{deviation} A from the {reference} A reference, beyond "
                    f"{TOLERANCE_ANGSTROM} A")}


def self_calibration(controls: Path) -> list[dict]:
    """Re-measure upstream's known-closed macrocycles under this run's own criterion."""
    out = []
    for chemistry, spec in sorted(CHEMISTRIES.items()):
        path = controls / spec["control"]
        if not path.is_file():
            out.append({"chemistry": chemistry, "control": spec["control"], "present": False,
                        "closed": False, "why": f"control structure is absent at {path}"})
            continue
        residues = atoms_by_residue(path)
        reading = measure(residues, *spec["control_endpoints"], spec["atoms"])
        verdict = judge(reading.get("measured"), spec["reference_angstrom"])
        out.append({"chemistry": chemistry, "control": spec["control"], "present": True,
                    "control_sha256": digest(path), "endpoints": list(map(list, spec["control_endpoints"])),
                    "atoms": list(spec["atoms"]), **reading, **verdict})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--controls", required=True, type=Path,
                    help="Directory of upstream's known-closed macrocycle fixtures")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))

    calibration = self_calibration(args.controls)
    broken = [row for row in calibration if not row["closed"]]
    if broken:
        raise SystemExit(
            "the closure criterion fails upstream's own known-closed macrocycles, so it "
            "cannot be trusted to judge a design: " + json.dumps(broken, indent=1) +
            "\nRefusing to emit a verdict. A criterion that rejects real cycles would report "
            "every design as open and read like a finding.")

    declared = (spec.get("design_constraints") or {}).get("closure") or {}
    chemistry = declared.get("chemistry")
    if chemistry not in CHEMISTRIES:
        raise SystemExit(
            f"design_constraints.closure.chemistry must be one of {sorted(CHEMISTRIES)}; "
            f"got {chemistry!r}. The closure chemistry decides which atoms form the bond, so "
            "it is not guessed from the coordinates.")
    endpoints = declared.get("endpoints")
    if (not isinstance(endpoints, list) or len(endpoints) != 2
            or not all(isinstance(e, dict) and "residue_name" in e and "residue_number" in e
                       for e in endpoints)):
        raise SystemExit(
            "design_constraints.closure.endpoints must be two entries, each with "
            "residue_name and residue_number in the structure's author numbering")

    profile = CHEMISTRIES[chemistry]
    residues = atoms_by_residue(args.structure)
    upstream = (endpoints[0]["residue_name"], int(endpoints[0]["residue_number"]))
    downstream = (endpoints[1]["residue_name"], int(endpoints[1]["residue_number"]))
    reading = measure(residues, upstream, downstream, profile["atoms"])
    verdict = judge(reading.get("measured"), profile["reference_angstrom"])
    finished = dt.datetime.now(dt.timezone.utc)

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"closure-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "macrocycle-closure-check@1",
            "env_id": "control-plane-python",
            "model_identity": {
                "criterion": "named-atom separation against a reference measured from "
                             "upstream's own known-closed fixture for that chemistry",
                "tolerance_angstrom": TOLERANCE_ANGSTROM,
                "chemistries": {name: {"atoms": list(s["atoms"]),
                                       "reference_angstrom": s["reference_angstrom"],
                                       "backbone_linkage": s["backbone_linkage"],
                                       "source": "tests/pipeline/test_canonical_polymer_ordering.py"}
                                for name, s in sorted(CHEMISTRIES.items())},
            },
            "randomness": {"seed": None, "pinned": True,
                           "note": "Deterministic geometry; no sampling."},
        },
        "candidates": [{
            "candidate_id": "closure-000",
            "chemistry": {"kind": chemistry, "length": len(residues)},
            "structure": {"path": str(args.structure), "sha256": digest(args.structure)},
            "closure": {
                "chemistry": chemistry,
                "atoms": list(profile["atoms"]),
                "backbone_linkage": profile["backbone_linkage"],
                "endpoints": [list(upstream), list(downstream)],
                "numbering": "author numbering, as supplied in the TargetSpec",
                "reference_angstrom": profile["reference_angstrom"],
                "tolerance_angstrom": TOLERANCE_ANGSTROM,
                **reading, **verdict,
            },
            "provenance_routes": [{"stage": "closure_validation",
                                   "capability": "macrocycle-closure-check@1"}],
            "scores": ([{"metric": "closure_distance_angstrom",
                         "value": reading["measured"], "stage": "as_supplied"}]
                       if reading.get("measured") is not None else []),
            "filters": [{"metric": "chemically_closed", "value": reading.get("measured"),
                         "threshold": profile["reference_angstrom"],
                         "tolerance": TOLERANCE_ANGSTROM,
                         "passed": verdict["closed"], "why": verdict["why"]}],
        }],
        "self_calibration": {
            "controls": calibration,
            "why": "Upstream's three known-closed macrocycles are re-measured under this "
                   "run's own criterion before any design is judged. A criterion that "
                   "rejected a real cycle would otherwise report every design as open, and "
                   "that reads like a finding rather than a fault.",
        },
        "denominators": {
            "generated": 1, "distinct_entities": 1, "evaluated": 1,
            "passed": 1 if verdict["closed"] else 0,
            "controls_checked": len(calibration),
            "controls_passed": sum(1 for row in calibration if row["closed"]),
        },
        "limitations": "One named bond per structure, judged on separation alone. It does not "
                       "check bond angles, chirality, strain or whether the ring is "
                       "sterically possible, and a passing distance is necessary for closure, "
                       "not sufficient for a synthesisable macrocycle. Historical control: "
                       "this station's archived cyclic run recorded a terminal C-N of 0.9942 A "
                       "against the 1.346 A reference, which this criterion rejects.",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 2)},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n",
                                               encoding="utf-8")
    print(json.dumps({"chemistry": chemistry, "measured_angstrom": reading.get("measured"),
                      "reference_angstrom": profile["reference_angstrom"],
                      "closed": verdict["closed"],
                      "controls_passed": cohort["denominators"]["controls_passed"],
                      "controls_checked": cohort["denominators"]["controls_checked"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
