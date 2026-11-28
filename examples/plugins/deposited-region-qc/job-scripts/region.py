"""Measure submitted residues in model 1 of a deposited experimental polypeptide."""
import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import runpy
from statistics import median

import Bio
from Bio.PDB.MMCIF2Dict import MMCIF2Dict


@dataclass(frozen=True)
class Site:
    alt_id: str
    occupancy: float
    xyz_A: tuple
    b_iso_A2: float | None


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def median_observed(values):
    values = [value for value in values if value is not None]
    return median(values) if values else None


def check_selection(selection, entry, chains, positions, authors):
    if not isinstance(selection, dict) or selection.keys() - {"entry", "chain", "region", "reference_atoms", "annotation_source"}:
        raise ValueError("Supply entry, chain, region and optional reference_atoms and annotation_source")
    if selection.get("entry") != entry:
        raise ValueError("Selected entry differs from the deposited entry")
    chain = selection.get("chain")
    if not isinstance(chain, str) or chain not in chains:
        raise ValueError(f"No deposited polypeptide with label_asym_id={chain!r}")
    if "annotation_source" in selection and not isinstance(selection["annotation_source"], str):
        raise ValueError("Supply the annotation source as a text locator")
    for name in ("region", "reference_atoms"):
        items = selection.get(name, [])
        if not isinstance(items, list) or (name == "region" and not items):
            raise ValueError("Supply at least one region position and an optional list of reference atoms")
        required = {"label_seq_id", "comp_id"} | ({"atom_id"} if name == "reference_atoms" else set())
        seen = set()
        for item in items:
            if (not isinstance(item, dict) or not required <= item.keys()
                    or item.keys() - required - {"auth_asym_id", "auth_seq_id", "ins_code"}
                    or type(item["label_seq_id"]) is not int
                    or not all(isinstance(item[k], str) and item[k] for k in required - {"label_seq_id"})):
                raise ValueError(f"Invalid {name} record; supply declared label_seq_id, comp_id and reference atom_id")
            position = item["label_seq_id"]
            key = chain, position
            if key not in positions:
                raise ValueError(f"Undeclared label position {chain}/{position}")
            row = positions[key]
            if row["mon_id"] != item["comp_id"]:
                raise ValueError(f"Selected comp_id differs from deposited identity at {chain}/{position}")
            identity = position, item.get("atom_id")
            if identity in seen:
                raise ValueError(f"Duplicate {name} selection at {chain}/{position}")
            seen.add(identity)
            auth = authors.get(key, (row["pdb_strand_id"], row["auth_seq_num"], row["pdb_ins_code"]))
            for field, observed in zip(("auth_asym_id", "auth_seq_id", "ins_code"), auth):
                if field in item and (observed == "?" or str(item[field]) != observed):
                    raise ValueError(f"Submitted {field} disagrees with, or is unknown in, {chain}/{position}")


def coordinates(cif, rows, chain, observed, requested):
    """The shared reader has already checked identity, coordinates, occupancy and duplicate sites."""
    atoms = defaultdict(list)
    fields = ("pdbx_PDB_model_num label_asym_id label_seq_id label_atom_id label_alt_id "
              "type_symbol occupancy Cartn_x Cartn_y Cartn_z B_iso_or_equiv")
    if "_atom_site.B_iso_or_equiv" not in cif:
        cif["_atom_site.B_iso_or_equiv"] = ["?"] * len(cif["_atom_site.label_atom_id"])
    for model, asym, seq, atom, alt, element, occ, x, y, z, b in rows(cif, "_atom_site", fields):
        if model != "1" or asym != chain or element.upper() in {"H", "D", "T"}:
            continue
        position = int(seq)
        if atom != "CA" and (position, atom) not in requested:
            continue
        if any(v in {".", "?"} for v in (occ, x, y, z)) or float(occ) == 0:
            continue
        if alt not in observed.get((chain, position), {}).get(atom, set()):
            raise ValueError("Coordinate site falls outside the verified deposited polymer mapping")
        if atom == "CA" and element.upper() != "C":
            raise ValueError("Expected a carbon atom for the polypeptide C-alpha")
        value = None if b in {".", "?"} else float(b)
        if value is not None and not math.isfinite(value):
            raise ValueError("Nonfinite deposited isotropic displacement parameter")
        atoms[position, atom].append(Site(alt, float(occ), tuple(map(float, (x, y, z))), value))
    for variants in atoms.values():
        variants.sort(key=lambda v: v.alt_id)
        if len(variants) > 1 and any(v.alt_id in {".", "?"} for v in variants):
            raise ValueError("Shared or unknown and alternate coordinates coexist for a single atom")
    return atoms


def ca_b(sites, diffraction):
    if not diffraction or not sites or any(s.b_iso_A2 is None for s in sites):
        return None
    return sum(s.occupancy * s.b_iso_A2 for s in sites) / sum(s.occupancy for s in sites)


def nearest_pair(ca, reference):
    # Matching named alternatives, or a common site, give a reproducible coordinate comparison.
    # Depositors need not encode correlated alternatives across different residues.
    pairs = [(math.dist(a.xyz_A, b.xyz_A), a.alt_id, b.alt_id) for a in ca for b in reference
             if "?" not in (a.alt_id, b.alt_id) and ("." in (a.alt_id, b.alt_id) or a.alt_id == b.alt_id)]
    if not pairs:
        return None
    distance, alt_ca, alt_ref = min(pairs)
    return {"distance_A": distance, "ca_alt_id": alt_ca, "reference_alt_id": alt_ref}


def numbering(position, chain, scheme, authors):
    key = chain, position
    author = authors.get(key)
    return {**scheme[key], "atom_site_author": (dict(zip(("auth_asym_id", "auth_seq_id", "ins_code"), author))
                                                if author else None)}


def measure(structure, selection, numbering_reader):
    cif = MMCIF2Dict(str(structure))
    entry, = cif["_entry.id"]
    methods = cif.get("_exptl.method", [])
    if not any(any(t in m.upper() for t in ("DIFFRACTION", "MICROSCOPY", "NMR")) for m in methods):
        raise ValueError("Requires deposited experimental diffraction, NMR or microscopy coordinates")
    diffraction = any("DIFFRACTION" in m.upper() for m in methods)
    records = runpy.run_path(str(numbering_reader))
    chains, scheme = records["polymer_positions"](cif)
    observed, authors = records["model_sites"](cif, chains, scheme)
    check_selection(selection, entry, chains, scheme, authors)
    chain = selection["chain"]
    region = [row["label_seq_id"] for row in selection["region"]]
    reference = [(row["label_seq_id"], row["atom_id"]) for row in selection.get("reference_atoms", [])]
    atoms = coordinates(cif, records["rows"], chain, observed, set(reference))
    ref_output = [{**numbering(pos, chain, scheme, authors), "atom_id": name,
                   "observed_sites": [asdict(s) for s in atoms[pos, name]]} for pos, name in reference]
    positions = []
    for pos in region:
        ca = atoms[pos, "CA"]
        site_atoms = observed.get((chain, pos), {})
        alts = {alt for ids in site_atoms.values() for alt in ids}
        distances = [nearest_pair(ca, atoms[key]) for key in reference]
        complete = bool(distances) and all(d is not None for d in distances)
        closest = min(range(len(distances)), key=lambda i: distances[i]["distance_A"]) if complete else None
        positions.append({**numbering(pos, chain, scheme, authors), "positive_occupancy_heavy_atom_names": sorted(site_atoms),
                          "named_alt_ids": sorted(alts - {".", "?"}), "unknown_alt_id": "?" in alts,
                          "ca_sites": [asdict(s) for s in ca], "ca_b_A2": ca_b(ca, diffraction),
                          "reference_distances": distances, "nearest_reference_index": closest,
                          "nearest_reference_distance_A": distances[closest]["distance_A"] if complete else None})
    chain_b = [ca_b(atoms[pos, "CA"], diffraction) for asym, pos in scheme if asym == chain]
    region_median = median_observed(row["ca_b_A2"] for row in positions)
    chain_median = median_observed(chain_b)
    measured = [row["nearest_reference_distance_A"] for row in positions if row["nearest_reference_distance_A"] is not None]
    selection_bytes = json.dumps(selection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return {
        "schema": "gx.deposited-region-qc/1", "entry": entry, "chain": chain, "entity": chains[chain], "model": 1,
        "experimental_methods": methods, "diffraction_b_summary": diffraction,
        "input_sha256": sha256(structure), "numbering_reader_sha256": sha256(numbering_reader),
        "parser": "Biopython " + Bio.__version__, "selection_sha256": hashlib.sha256(selection_bytes).hexdigest(),
        "selection": selection, "region_positions": positions, "reference_atoms": ref_output,
        "region_declared": len(region), "region_observed": sum(bool(r["positive_occupancy_heavy_atom_names"]) for r in positions),
        "region_ca_observed": sum(bool(r["ca_sites"]) for r in positions),
        "region_b_observed": sum(r["ca_b_A2"] is not None for r in positions),
        "region_alt_positions": sum(bool(r["named_alt_ids"]) for r in positions),
        "region_ca_b_median_A2": region_median, "chain_declared": len(chain_b),
        "chain_b_observed": sum(v is not None for v in chain_b), "chain_ca_b_median_A2": chain_median,
        "region_minus_chain_ca_b_A2": region_median - chain_median if region_median is not None else None,
        "reference_requested": len(reference), "reference_observed": sum(bool(row["observed_sites"]) for row in ref_output),
        "distance_observed": len(measured), "min_nearest_reference_A": min(measured, default=None),
        "median_nearest_reference_A": median_observed(measured),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", type=Path, required=True)
    parser.add_argument("--selection", required=True)
    parser.add_argument("--numbering-reader", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = measure(args.structure, json.loads(args.selection), args.numbering_reader)
    result["selection_json"] = args.selection
    args.out.mkdir(exist_ok=True, parents=True)
    (args.out / "region-qc.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
