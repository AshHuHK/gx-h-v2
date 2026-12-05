"""Expose shared residue identities and finite coordinates to the existing cofold evaluators."""
import gzip
import math

from .parser import BACKBONE_ATOMS, parse_structure_text


def evaluation_structure(path, classify, annotation_markers):
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
        text = stream.read()
    parsed = parse_structure_text(text, source_path=str(path))
    chains = {}
    for name, chain in parsed.chains.items():
        residues = []
        for residue in chain.residues:
            atoms = [a for a in residue.atoms.values() if all(math.isfinite(v) for v in a.coord)]
            coords = {a.atom_name: a.coord for a in atoms}
            if residue.comp_id in ("HOH", "DOD", "WAT"):
                continue
            if not any(a.group_pdb == "ATOM" for a in residue.atoms.values()) and not BACKBONE_ATOMS.issubset(coords):
                continue
            aa1, kind = classify(residue.comp_id)
            heavy = [a for a in atoms if not a.is_hydrogen]
            entity_ids = {a.label_entity_id for a in residue.atoms.values() if a.label_entity_id}
            residues.append({"chain": name, "label_asym_id": residue.label_asym_id,
                             "label_entity_id": next(iter(entity_ids)) if len(entity_ids) == 1 else None,
                             "auth_seq_id": residue.auth_seq_id, "label_seq_id": residue.label_seq_id,
                             "ins_code": residue.ins_code, "comp_id": residue.comp_id, "aa1": aa1,
                             "chem_class": kind, "is_d_aa": kind == "d_aa", "atoms": coords,
                             "elements": {a.atom_name: a.element for a in atoms},
                             "heavy_coords": [a.coord for a in heavy], "bfacs": [a.bfactor for a in heavy]})
        if residues:
            residues.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
            for index, residue in enumerate(residues, 1):
                residue["seq_idx"] = index
            chains[name] = residues
    connections = []
    for conn in parsed.struct_conns:
        row = {"id": conn.conn_id, "conn_type_id": conn.conn_type_id, "details": conn.details}
        for partner in ("ptnr1", "ptnr2"):
            for scheme in ("label", "auth"):
                for attr in ("asym_id", "seq_id"):
                    name = f"{partner}_{scheme}_{attr}"
                    value = getattr(conn, name)
                    row[name] = str(value) if value is not None else "?"
            row[f"{partner}_label_atom_id"] = getattr(conn, f"{partner}_atom_id")
        connections.append(row)
    return chains, connections, any(marker in text for marker in annotation_markers)


def annotate_connection(cif_text, first, atom1, second, atom2, kind, distance, *, record_id, marker, comment):
    """Add one attributed link without replacing another native connection or its metadata."""
    import gemmi

    document = gemmi.cif.read_string(cif_text)
    block = document.sole_block()
    fields = block.get_mmcif_category("_struct_conn.", raw=True)
    link = {"id": record_id, "conn_type_id": kind, "details": marker, "pdbx_dist_value": f"{distance:.3f}"}
    for partner, residue, atom in (("ptnr1", first, atom1), ("ptnr2", second, atom2)):
        seq = residue["label_seq_id"] if residue["label_seq_id"] is not None else residue["seq_idx"]
        link.update({f"{partner}_label_asym_id": residue["label_asym_id"] or residue["chain"],
                     f"{partner}_label_comp_id": residue["comp_id"], f"{partner}_label_seq_id": str(seq),
                     f"{partner}_label_atom_id": atom, f"{partner}_auth_asym_id": residue["chain"],
                     f"{partner}_auth_comp_id": residue["comp_id"], f"{partner}_auth_seq_id": str(residue["auth_seq_id"]),
                     f"pdbx_{partner}_PDB_ins_code": residue.get("ins_code") or "?",
                     f"{partner}_symmetry": "1_555"})
    count = len(next(iter(fields.values()), ()))
    for name in link:
        fields.setdefault(name, ["?"] * count)
    for name, values in fields.items():
        value = link.get(name)
        values.append("?" if value in (None, "?") else gemmi.cif.quote(value))
    block.set_mmcif_category("_struct_conn.", fields, raw=True)
    return document.as_string().rstrip() + "\n" + comment + "\n"
