"""Reference readings from the separately archived fixed-column Top7 PDB rendition."""
import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import median

import numpy as np

HERE = Path(__file__).resolve().parent
MATERIALS = HERE.parent / "science_capabilities/structure_controls/materials"
STRUCTURE = MATERIALS / "1QYS.cif"
PDB = MATERIALS / "1QYS.pdb"
FORMAL = HERE / "controls.json"
SOURCE = HERE.parent / "science_capabilities/structure_controls/sources.json"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def check_frozen(value, frozen, path=()):
    """Compare derived float readbacks to 1e-12. Identities, counts and declared tolerances remain exact."""
    if type(value) is not type(frozen):
        raise AssertionError(f"Reference type mismatch at {path}")
    if isinstance(value, dict):
        if value.keys() != frozen.keys():
            raise AssertionError(f"Reference fields differ at {path}")
        for key, item in value.items():
            check_frozen(item, frozen[key], (*path, key))
    elif isinstance(value, list):
        for idx, (actual, recorded) in enumerate(zip(value, frozen, strict=True)):
            check_frozen(actual, recorded, (*path, idx))
    elif isinstance(value, float) and path[-1] != "abs_tol":
        if not math.isclose(value, frozen, rel_tol=0, abs_tol=1e-12):
            raise AssertionError(f"Reference number differs at {path}: {value} vs {frozen}")
    elif value != frozen:
        raise AssertionError(f"Reference differs at {path}: {value} vs {frozen}")


def pdb_records():
    sources = {Path(s["file"]).name: s["sha256"] for s in json.loads(SOURCE.read_bytes())}
    for path in (PDB, STRUCTURE):
        if digest(path) != sources[path.name]:
            raise ValueError(f"Public archive version changed: {path.name}")
    sequence, atoms = [], {}
    for line in PDB.read_text().splitlines():
        if line.startswith("SEQRES") and line[11] == "A":
            sequence.extend(line[19:70].split())
        if line[:6].strip() in {"ATOM", "HETATM"} and line[21] == "A" and line[76:78].strip() not in {"H", "D"}:
            number = int(line[22:26])
            if 1 <= number <= len(sequence) and sequence[number - 1] == line[17:20].strip():
                assert float(line[54:60]) > 0 and line[16] == line[26] == " ", (number, line)
                atoms[number, line[12:16].strip()] = (
                    np.array([float(line[i:i + 8]) for i in (30, 38, 46)]), float(line[60:66]))
    assert len(sequence) == 106 and sum(atom == "CA" for _, atom in atoms) == 92
    return sequence, atoms


def readback(region, references):
    sequence, atoms = pdb_records()
    selector = {"entry": "1QYS", "chain": "A",
                "region": [{"label_seq_id": p, "comp_id": sequence[p - 1]} for p in region],
                "reference_atoms": [{"label_seq_id": p, "comp_id": sequence[p - 1], "atom_id": a} for p, a in references]}
    chain_b = [v[1] for (p, a), v in atoms.items() if a == "CA"]
    region_b = [atoms[p, "CA"][1] for p in region if (p, "CA") in atoms]
    distances = []
    per_residue = []
    for p in region:
        ca = atoms.get((p, "CA"))
        values = [float(np.linalg.norm(ca[0] - atoms[key][0])) if ca and key in atoms else None for key in references]
        if values and None not in values:
            distances.append(min(values))
        per_residue.append({"position": p, "ca_b_A2": ca[1] if ca else None, "distance_A_by_ref": values})
    summary = {"region_declared": len(region), "region_observed": sum(any(p == r for p, _ in atoms) for r in region),
               "region_ca_observed": len(region_b), "region_b_observed": len(region_b), "region_alt_positions": 0,
               "reference_requested": len(references), "reference_observed": sum(key in atoms for key in references),
               "distance_observed": len(distances), "region_ca_b_median_A2": median(region_b) if region_b else None,
               "chain_ca_b_median_A2": median(chain_b),
               "min_nearest_reference_A": min(distances, default=None),
               "median_nearest_reference_A": median(distances) if distances else None}
    return {"selection": selector, "summary": summary, "positions": per_residue}


def report():
    return {"entry": "1QYS", "model": 1, "chain": "A", "pdb_sha256": digest(PDB), "mmcif_sha256": digest(STRUCTURE),
            "source": "https://files.rcsb.org/download/1QYS.pdb",
            "source_lineage": "Separate coordinate representations of one experimental deposition.",
            "positive": readback([3, 4, 5], [(20, "OG1"), (5, "OE1")]),
            "negative": readback([1, 2, 4], [(5, "OE1"), (17, "CZ")])}


def fixture_manifest(report):
    relative = "../science_capabilities/structure_controls/materials/1QYS.cif"
    cases = []
    for kind in ("positive", "negative"):
        reference = report[kind]
        cases.append({"id": "top7-" + kind, "control": kind, "inputs": {"structure": relative},
                      "parameters": {"selection": json.dumps(reference["selection"], separators=(",", ":"))},
                      "output": "region-qc.json", "checks": [
                          {"pointer": "/" + key, "expected": value, "abs_tol": 0 if isinstance(value, int) else 1e-8}
                          for key, value in reference["summary"].items() if value is not None]})
    for name, patch, note in [
            ("wrong-chain", {"chain": "Z"}, "No deposited polypeptide with label_asym_id='Z'"),
            ("wrong-identity", {"region": [{"label_seq_id": 3, "comp_id": "GLY"}]},
             "Selected comp_id differs from deposited identity at A/3")]:
        selector = {**report["positive"]["selection"], **patch}
        cases.append({"id": name, "control": "error", "inputs": {"structure": relative},
                      "parameters": {"selection": json.dumps(selector, separators=(",", ":"))},
                      "expected_error": {"stderr_contains": note}})
    return {"schema": "gx.plugin-fixtures/1", "capability": "deposited-region-qc@1", "cases": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", action="store_true", help="Print the public controls derived from the PDB rendition")
    args = parser.parse_args()
    data = report()
    print(json.dumps(fixture_manifest(data) if args.fixtures else data, indent=2, allow_nan=False))
