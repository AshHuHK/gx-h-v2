"""Index numbering, positive-occupancy positions and explicit links in a deposited polypeptide."""
import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path

import Bio
from Bio.PDB.MMCIF2Dict import MMCIF2Dict


def rows(cif, category, fields):
    columns = [cif[category + "." + name] for name in fields.split()]
    return zip(*columns, strict=True)


def polymer_positions(cif):
    polymer = {ent for ent, kind in rows(cif, "_entity_poly", "entity_id type") if kind.startswith("polypeptide(")}
    chains = {chain: ent for chain, ent in rows(cif, "_struct_asym", "id entity_id") if ent in polymer}
    if not chains:
        raise ValueError("No polypeptide chains in the deposited entry")
    sequence = {}
    for ent, seq, comp in rows(cif, "_entity_poly_seq", "entity_id num mon_id"):
        if ent not in polymer:
            continue
        key = ent, int(seq)
        if key in sequence:
            raise ValueError(f"Duplicate or microheterogeneous entity position {key}")
        sequence[key] = comp
    positions = {}
    fields = "asym_id entity_id seq_id mon_id pdb_strand_id pdb_seq_num auth_seq_num pdb_ins_code"
    for chain, ent, seq, comp, strand, pdb_num, auth_num, ins in rows(cif, "_pdbx_poly_seq_scheme", fields):
        if chain not in chains:
            continue
        number = int(seq)
        key = chain, number
        if key in positions or chains[chain] != ent or sequence.get((ent, number)) != comp:
            raise ValueError(f"Sequence scheme disagrees with the deposited entity or repeats position {key}")
        positions[key] = {"label_seq_id": number, "mon_id": comp, "pdb_strand_id": strand,
                          "pdb_seq_num": pdb_num, "auth_seq_num": auth_num, "pdb_ins_code": ins}
    expected = {(chain, num) for chain, ent in chains.items() for e, num in sequence if e == ent}
    if not expected or positions.keys() != expected:
        raise ValueError("Incomplete deposited chain-to-entity sequence scheme")
    return chains, positions


def model_sites(cif, chains, positions):
    sites = defaultdict(lambda: defaultdict(set))
    authors = {}
    fields = ("pdbx_PDB_model_num label_asym_id label_entity_id label_seq_id label_comp_id label_atom_id "
              "type_symbol label_alt_id occupancy Cartn_x Cartn_y Cartn_z auth_asym_id auth_seq_id pdbx_PDB_ins_code")
    if "1" not in cif["_atom_site.pdbx_PDB_model_num"]:
        raise ValueError("Requires deposited coordinates for model 1")
    for model, chain, ent, seq, comp, atom, element, alt, occ, x, y, z, strand, auth, ins in rows(cif, "_atom_site", fields):
        if model != "1" or chain not in chains or element.upper() in {"H", "D", "T"}:
            continue
        if any(value in {".", "?"} for value in (occ, x, y, z)):
            continue
        occupancy, *xyz = map(float, (occ, x, y, z))
        if not math.isfinite(occupancy) or not 0 <= occupancy <= 1 or not all(map(math.isfinite, xyz)):
            raise ValueError("Nonfinite coordinate or invalid occupancy")
        if occupancy == 0:
            continue
        key = chain, int(seq)
        if chains[chain] != ent or key not in positions or positions[key]["mon_id"] != comp:
            raise ValueError(f"Atom disagrees with deposited label position {key}")
        author = (strand, auth, ins)
        if authors.setdefault(key, author) != author:
            raise ValueError(f"Inconsistent author mapping within observed position {key}")
        if alt in sites[key][atom]:
            raise ValueError(f"Duplicate model-1 atom site {key}, {atom}, {alt}")
        sites[key][atom].add(alt)
    return sites, authors


def disulfides(cif, chains, positions, sites):
    records = []
    if "_struct_conn.id" not in cif:
        return records
    fields = ["id", "conn_type_id"]
    endpoints = ("label_asym_id", "label_seq_id", "label_comp_id", "label_atom_id", "symmetry",
                 "auth_asym_id", "auth_seq_id")
    for partner in ("ptnr1", "ptnr2"):
        fields.extend(partner + "_" + name for name in endpoints)
    optional = ("pdbx_dist_value", "pdbx_ptnr1_label_alt_id", "pdbx_ptnr2_label_alt_id",
                "pdbx_ptnr1_PDB_ins_code", "pdbx_ptnr2_PDB_ins_code")
    fields.extend(name for name in optional if "_struct_conn." + name in cif)
    for values in rows(cif, "_struct_conn", " ".join(fields)):
        row = dict(zip(fields, values, strict=True))
        if row["conn_type_id"].lower() != "disulf":
            continue
        partners = []
        for prefix in ("ptnr1", "ptnr2"):
            partner = {name: row[prefix + "_" + name] for name in endpoints}
            alt = row.get("pdbx_" + prefix + "_label_alt_id")
            partner.update(label_alt_id=alt, pdb_ins_code=row.get("pdbx_" + prefix + "_PDB_ins_code"))
            chain = partner["label_asym_id"]
            if chain in chains:
                key = chain, int(partner["label_seq_id"])
                if key not in positions or partner["label_comp_id"] != positions[key]["mon_id"]:
                    raise ValueError(f"Connection {row['id']} disagrees with polymer position {key}")
                deposited = sites.get(key, {}).get(partner["label_atom_id"], set())
                partner["model_1_atom_alt_ids"] = sorted(deposited)
                partner["model_1_atom_observed"] = bool(deposited) if alt in {None, ".", "?"} else alt in deposited
            partners.append(partner)
        records.append({"id": row["id"], "type": row["conn_type_id"], "deposited_distance_A": row.get("pdbx_dist_value"),
                        "partners": partners})
    return records


def measure(path):
    cif = MMCIF2Dict(path)
    entry, = cif["_entry.id"]
    methods = cif.get("_exptl.method", [])
    if not methods or not any(any(word in method.upper() for word in ("DIFFRACTION", "NMR", "MICROSCOPY"))
                              for method in methods):
        raise ValueError("Requires a deposited diffraction, NMR or microscopy experiment")
    chains, positions = polymer_positions(cif)
    sites, authors = model_sites(cif, chains, positions)
    links = disulfides(cif, chains, positions, sites)
    output = []
    for chain, ent in chains.items():
        residues = []
        for key in sorted(key for key in positions if key[0] == chain):
            observed = key in authors
            alts = {alt for conformers in sites.get(key, {}).values() for alt in conformers}
            author = dict(zip(("auth_asym_id", "auth_seq_id", "pdbx_PDB_ins_code"), authors[key])) if observed else None
            residues.append({**positions[key], "observed": observed, "atom_site_author": author,
                             "named_alt_ids": sorted(alts - {".", "?"})})
        output.append({"label_asym_id": chain, "entity_id": ent, "declared_positions": len(residues),
                       "observed_positions": sum(r["observed"] for r in residues),
                       "alt_positions": sum(bool(r["named_alt_ids"]) for r in residues), "positions": residues})
    return {"schema": "gx.deposited-polymer-record-qc/1", "entry": entry, "model": 1, "experimental_methods": methods,
            "input_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "parser": "Biopython " + Bio.__version__,
            "declared_positions": len(positions), "observed_positions": len(authors),
            "alt_positions": sum(row["alt_positions"] for row in output), "disulfide_records": len(links),
            "struct_conn_present": "_struct_conn.id" in cif, "chains": output, "disulfides": links}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = measure(args.structure)
    args.out.mkdir(exist_ok=True, parents=True)
    (args.out / "polymer-records.json").write_text(json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n")
