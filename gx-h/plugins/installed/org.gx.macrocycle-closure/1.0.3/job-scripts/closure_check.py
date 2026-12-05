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
import datetime as dt
import gzip
import hashlib
import json
import math
import sys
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


# The published worker is launched in isolation (-I). Use the same structure operator as settlement.
for ancestor in Path(__file__).resolve().parents:
    if (ancestor / "gx_libs" / "gx_struct_math").is_dir():
        sys.path.insert(0, str(ancestor / "gx_libs"))
        break
from gx_struct_math import parse_structure_text


def read_structure(path):
    with _open(path) as handle:
        return parse_structure_text(handle.read(), source_path=path.name.removesuffix(".gz"),
                                    strip_origin_sidechains=False)


def atoms_by_residue(structure, chain_id=None):
    """Keep author numbering and insertion codes when measuring within the selected chain."""
    return {
        (chain.chain_id, res.comp_id, res.auth_seq_id, res.ins_code): {
            name: atom.coord for name, atom in res.atoms.items()
        }
        for chain in structure.chains.values() if chain_id is None or chain.chain_id == chain_id
        for res in chain.residues
    }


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
    if first_key[0] != second_key[0]:
        return {"measured": None, "why": "The two named endpoints belong to different chains."}
    a, b = first.get(atoms[0]), second.get(atoms[1])
    if a is None or b is None:
        return {"measured": None,
                "why": f"atom {atoms[0]} on {upstream} or {atoms[1]} on {downstream} is absent, "
                       "so the closure cannot be measured and is not assumed"}
    return {"measured": round(math.dist(a, b), 4), "source_chain": first_key[0]}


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
        residues = atoms_by_residue(read_structure(path))
        reading = measure(residues, *spec["control_endpoints"], spec["atoms"])
        verdict = judge(reading.get("measured"), spec["reference_angstrom"])
        out.append({"chemistry": chemistry, "control": spec["control"], "present": True,
                    "control_sha256": digest(path), "endpoints": list(map(list, spec["control_endpoints"])),
                    "atoms": list(spec["atoms"]), **reading, **verdict})
    return out


FROZEN_CHEMISTRY = {"head_to_tail_amide": "head_tail", "disulfide": "disulfide",
                    "sidechain_lactam": "isopeptide"}


def declared_closure(spec, structure):
    constraints = spec.get("design_constraints") or {}
    legacy = constraints.get("closure")
    chemistry = legacy.get("chemistry") if isinstance(legacy, dict) else FROZEN_CHEMISTRY.get(constraints.get("chemistry"))
    entities = spec.get("entities") or []
    # A binder declaration selects the measured object even if the target has a better-looking bond.
    declared = []
    for role in ("binder", "ligand"):
        declared = [e for e in entities if e.get("role") == role]
        if declared:
            break
    scope = None
    if declared:
        ids = {entity.get("chain") for entity in declared}
        if len(ids) != 1:
            return {"chemistry": chemistry, "why": "Multiple declared chains could be the evaluated object."}, None
        name = ids.pop()
        chain = structure.chain(name)
        if chain is None:
            return {"chemistry": chemistry, "why": f"Declared chain {name} is absent."}, name
        scope = chain.chain_id
    target_ids = [entity["chain"] for entity in entities if entity.get("role") == "target" and entity.get("chain")]
    targets, missing = structure.declared_chains(target_ids)
    if not declared and missing:
        return {"chemistry": chemistry, "why": f"Declared target chain(s) absent from structure: {', '.join(missing)}."}, None
    if isinstance(legacy, dict):
        # Older named endpoints can qualify their own chain. Keep that qualifier when
        # resolving identical residue numbers on different molecules.
        for endpoint in (legacy.get("endpoints") or ()):
            if not isinstance(endpoint, dict):
                continue
            name = endpoint.get("chain") or endpoint.get("auth_asym_id") or endpoint.get("chain_id")
            if name is None:
                continue
            chain = structure.chain(name)
            if chain is None or (scope is not None and chain.chain_id != scope):
                return {"chemistry": chemistry, "why": f"Endpoint chain {name} does not match the evaluated chain."}, scope
            scope = chain.chain_id
    if scope is None and target_ids:
        # Standard design TargetSpecs may declare just the receptor. A unique separate
        # chain is the designed object. A single-chain target can itself be a cyclic control.
        candidates = set(structure.chains) - targets
        if len(candidates) == 1:
            scope = candidates.pop()
        elif len(structure.chains) == 1:
            scope = next(iter(structure.chains))
        else:
            return {"chemistry": chemistry, "why": "No unique evaluated chain in the target-only specification."}, None
    if isinstance(legacy, dict):
        return legacy, scope
    if not chemistry:
        return {}, scope
    expected = CHEMISTRIES[chemistry]["atoms"]
    matches = set()
    for conn in structure.struct_conns:
        if conn.conn_type_id.lower() not in {"covale", "disulf", "link", "ssbond"}:
            continue
        sides = [(conn.ptnr1_auth_asym_id, conn.ptnr1_comp_id, conn.ptnr1_auth_seq_id, conn.ptnr1_atom_id),
                 (conn.ptnr2_auth_asym_id, conn.ptnr2_comp_id, conn.ptnr2_auth_seq_id, conn.ptnr2_atom_id)]
        if sides[0][0] != sides[1][0] or None in (sides[0][2], sides[1][2]):
            continue
        if tuple(s[3] for s in sides) != expected:
            sides.reverse()
        if tuple(s[3] for s in sides) != expected:
            continue
        chain = structure.chains.get(sides[0][0])
        if not chain or (scope is not None and chain.chain_id != scope):
            continue
        if chemistry == "head_tail" and (sides[0][2], sides[1][2]) != (
                chain.residues[-1].auth_seq_id, chain.residues[0].auth_seq_id):
            continue
        if expected[0] == expected[1]:
            sides.sort()
        if all(sum(r.auth_seq_id == n and r.comp_id == comp for r in chain.residues) == 1
               for _, comp, n, _ in sides):
            matches.add(tuple(sides))
    if len(matches) != 1:
        return {"chemistry": chemistry}, scope
    a, b = matches.pop()
    return {"chemistry": chemistry,
            "endpoints": [{"residue_name": side[1], "residue_number": side[2]} for side in (a, b)]}, a[0]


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

    structure = read_structure(args.structure)
    declared, declared_chain = declared_closure(spec, structure)
    chemistry = declared.get("chemistry")
    if chemistry not in CHEMISTRIES:
        raise SystemExit(
            f"Supply the declared chemistry ({sorted(FROZEN_CHEMISTRY)}) or an explicit legacy closure; "
            f"got {chemistry!r}. The closure chemistry decides which atoms form the bond, so "
            "it is not guessed from the coordinates.")
    endpoints = declared.get("endpoints")
    profile = CHEMISTRIES[chemistry]
    residues = atoms_by_residue(structure, declared_chain)
    if (isinstance(endpoints, list) and len(endpoints) == 2
            and all(isinstance(e, dict) and "residue_name" in e and "residue_number" in e for e in endpoints)):
        pair = [(e["residue_name"], int(e["residue_number"])) for e in endpoints]
        reading = measure(residues, *pair, profile["atoms"])
        if declared_chain is None and reading.get("source_chain"):
            declared_chain = reading["source_chain"]
            residues = atoms_by_residue(structure, declared_chain)
    else:
        pair = []
        reading = {"measured": None, "why": declared.get("why") or
                   "No unique deposited connection identifies the declared closure on the evaluated chain."}
    verdict = judge(reading["measured"], profile["reference_angstrom"])
    if reading["measured"] is None:
        verdict.update(closed=None, status="UNASSESSED", why=reading["why"])
    finished = dt.datetime.now(dt.timezone.utc)

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"closure-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "macrocycle-closure-check@4",
            "env_id": "control-plane-python",
            "model_identity": {
                "self_calibration": {"controls": calibration, "why": "Re-measure the three deposited controls before evaluating the supplied closure."},
                "criterion": "named-atom separation against a reference measured from "
                             "upstream's own known-closed fixture for that chemistry",
                "tolerance_angstrom": TOLERANCE_ANGSTROM,
                "chemistries": {name: {"atoms": list(s["atoms"]),
                                       "reference_angstrom": s["reference_angstrom"],
                                       "backbone_linkage": s["backbone_linkage"],
                                       "source": "tests/pipeline/test_canonical_polymer_ordering.py"}
                                for name, s in sorted(CHEMISTRIES.items())},
            },
            "randomness": {"mode": "deterministic", "seed": None},
        },
        "candidates": [{
            "candidate_id": "closure-000",
            "chemistry": next(name for name, profile_id in FROZEN_CHEMISTRY.items() if profile_id == chemistry),
            **({"length": len(residues)} if residues and (declared_chain or pair) else {}),
            "structure": {"path": str(args.structure), "sha256": digest(args.structure)},
            "closure": {
                "source_chain": declared_chain, "target_spec_sha256": digest(args.target_spec),
                "chemistry": chemistry,
                "atoms": list(profile["atoms"]),
                "backbone_linkage": profile["backbone_linkage"],
                "endpoints": [list(endpoint) for endpoint in pair],
                "numbering": "author numbering, as supplied in the TargetSpec",
                "reference_angstrom": profile["reference_angstrom"],
                "tolerance_angstrom": TOLERANCE_ANGSTROM,
                **reading, **verdict,
            },
            **({"verdicts": {"geometry_verdict": "UNASSESSED", "overall_verdict": "INSUFFICIENT_EVIDENCE",
                             "insufficient_evidence_reasons": [reading["why"]]}} if reading["measured"] is None else {}),
            "provenance_routes": [{"stage": "independent_recalculation",
                                   "capability": "macrocycle-closure-check@4"}],
            "scores": ([{"metric": "closure_distance_angstrom",
                         "value": reading["measured"], "capability": "macrocycle-closure-check@4", "unit": "angstrom"}]
                       if reading.get("measured") is not None else []),
            "filters": [{"filter": "chemically_closed", "capability": "macrocycle-closure-check@4", "measured": reading.get("measured"),
                         "threshold": profile["reference_angstrom"],
                         "passed": verdict["closed"]}] if reading["measured"] is not None else [],
        }],
        "denominators": {
            "generated": 1, "distinct_entities": 1, "evaluated": int(reading["measured"] is not None),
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
