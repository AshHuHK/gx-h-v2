"""Compare coordinate input with the polymer a PyRosetta Pose actually read."""
from .parser import parse_structure_file


def structure_chains(path):
    return parse_structure_file(path).chains


def chain_reading(source, pose, chain_id):
    residues = source[chain_id].residues
    declared = "".join(r.one_letter for r in residues)
    supplied = {(r.auth_seq_id, r.ins_code or "") for r in residues if "CA" in r.atoms}
    loaded = []
    actual = set()
    info = pose.pdb_info()
    for index in range(1, pose.total_residue() + 1):
        if info.chain(index) == chain_id:
            residue = pose.residue(index)
            loaded.append(residue.name1())
            if residue.has("CA"):
                actual.add((info.number(index), info.icode(index).strip()))
    received = "".join(loaded)
    # An unrecognized modified residue has no exact one-letter identity comparison.
    comparable = all(symbol in "ACDEFGHIKLMNPQRSTVWY" for symbol in declared + received)
    lost = bool(declared) and (not received or (comparable and received != declared))
    return {"source_sequence": declared, "received_sequence": received,
            "source_ca_count": len(supplied), "received_ca_count": len(actual),
            "paired_ca_count": len(supplied & actual) if not lost else 0, "identity_lost": lost}
