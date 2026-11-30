"""Map Nth1 proposal positions against the native substrate and regulatory partner."""
import hashlib
import math
from collections import defaultdict
from pathlib import Path

from scipy.spatial import cKDTree


# UniProtKB P32356 active sites, binding sites, and sites with reported activity
# effects in single- or multiple-mutant backgrounds.
CATALYTIC = {478, 674}
SUBSTRATE = {302, 309, 310, 346, 355, 356, 357, 424, 473, 476}
CALCIUM = {114, 116, 118, 120, 125}
MUTAGENESIS = {20, 21, 58, 60, 83, 120, 135, 149, 260, 475, 478, 674, 686, 690, 691}
REGULATORY = {120, 124, 686, 690, 691}
PROTECTED = CATALYTIC | SUBSTRATE | CALCIUM | MUTAGENESIS | REGULATORY
PDB_DIGESTS = {
    "5M4A": "ee3718ee78ccb22854cd74d498c0ad837520093eab89c172e39ee58daa54f7ad",
    "5N6N": "ac2e38a53c5fc9a4e67600fc83cfa01c1ebdccd9da4a15c69443e4e5d345424a",
}


def atom_records(data):
    for line in data.decode("ascii").splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith(("ATOM  ", "HETATM")) or line[16] not in " A":
            continue
        if line[76:78].strip() in {"H", "D"}:
            continue
        yield (line[:6].strip(), line[21], int(line[22:26]), line[17:20].strip(),
               line[12:16].strip(), [float(line[i:i+8]) for i in (30, 38, 46)],
               float(line[60:66]))


def crystal_contacts(path, pdb_id, sequence, amino):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != PDB_DIGESTS[pdb_id]:
        raise ValueError(f"Expected registered {pdb_id} PDB coordinates.")
    chain = "A" if pdb_id == "5M4A" else "C"
    residues, partners = defaultdict(list), defaultdict(list)
    for record, label, pos, res, atom, xyz, _ in atom_records(raw):
        if label == chain and record == "ATOM":
            if res not in amino or not 1 <= pos <= len(sequence) or amino[res] != sequence[pos - 1]:
                continue  # Expression tag and experimentally modified or unregistered residues.
            residues[pos].append(xyz)
        if pdb_id == "5M4A" and label == "B" and res == "GLC" and pos in {1, 2}:
            partners["trehalose"].append(xyz)
        if pdb_id == "5N6N":
            if label in {"A", "B"} and (record == "ATOM" or res == "CAS"):
                partners["bmh1"].append(xyz)
            if label == "C" and res == "CA" and pos == 801:
                partners["calcium"].append(xyz)
    required_partners = {"trehalose"} if pdb_id == "5M4A" else {"bmh1", "calcium"}
    if required_partners != partners.keys():
        raise ValueError(f"Incomplete {pdb_id} ligand or partner mapping.")
    distances = {}
    for kind, points in partners.items():
        tree = cKDTree(points)
        distances[kind] = {pos: float(tree.query(atoms, k=1)[0].min()) for pos, atoms in residues.items()}
    return distances


def site_evidence(normalized, mapping, sequence, trehalose_path, bmh1_path, amino):
    if mapping["structure_kind"] != "predicted":
        raise ValueError("The current Nth1 proposal uses the registered AlphaFold monomer with pLDDT.")
    coords, confidence = defaultdict(dict), {}
    for _, _, index, _, atom, xyz, b_factor in atom_records(normalized):
        pos = mapping["reference_start"] + index - 1
        coords[pos][atom] = xyz
        if atom == "CA":
            confidence[pos] = b_factor
    sugar = crystal_contacts(trehalose_path, "5M4A", sequence, amino)["trehalose"]
    complex_contacts = crystal_contacts(bmh1_path, "5N6N", sequence, amino)
    ligand, partner = complex_contacts["calcium"], complex_contacts["bmh1"]
    observed = sorted(set(coords) & set(sugar) & set(partner) & set(ligand))
    site_info = {}
    exclusions = defaultdict(int)
    for pos in observed:
        catalytic_distance = min(math.dist(coords[pos]["CA"], coords[i]["CA"]) for i in CATALYTIC)
        checks = {
            "outside_catalytic_domain": pos < 180,
            "mobile_lid_683_702": 683 <= pos <= 702,
            "annotated_functional_or_mutagenesis_site": pos in PROTECTED,
            "plddt_below_80": confidence[pos] < 80,
            "within_12A_catalytic_CA": catalytic_distance < 12,
            "within_10A_trehalose": sugar[pos] < 10,
            "within_6A_bmh1": partner[pos] < 6,
            "within_10A_calcium": ligand[pos] < 10,
        }
        for reason, excluded in checks.items():
            exclusions[reason] += int(excluded)
        if not any(checks.values()):
            site_info[pos] = {
                "af_plddt": confidence[pos], "min_catalytic_CA_A": round(catalytic_distance, 4),
                "min_bound_trehalose_heavy_atom_A": round(sugar[pos], 4),
                "min_bmh1_heavy_atom_A": round(partner[pos], 4),
                "min_calcium_heavy_atom_A": round(ligand[pos], 4),
            }
    metadata = {
        "crystal_study": "https://doi.org/10.1073/pnas.1714491114",
        "feature_source": "https://rest.uniprot.org/uniprotkb/P32356.json",
        "functional_and_mutagenesis_positions": sorted(PROTECTED),
        "crystal_sources": {pdb: {"url": f"https://files.rcsb.org/download/{pdb}.pdb", "sha256": sha}
                            for pdb, sha in PDB_DIGESTS.items()},
        "crystal_mapping": "5M4A chain A (Nth1) and B (two linked glucose units). 5N6N chain C (Nth1 and calcium 801) and chains A/B (Bmh1). Both DBREF align directly to P32356.",
        "rule": "Restrict to catalytic domain 180-751, exclude mobile lid 683-702. Require WT residue atoms in both crystals, a mapped AlphaFold backbone with CA pLDDT >=80, no listed functional/mutagenesis position, AF CA >=12 A from both catalytic CAs, crystal heavy-atom distances >=10 A to trehalose, >=6 A to Bmh1 and >=10 A to calcium.",
        "n_mapped": len(coords), "n_observed_both_crystals": len(observed),
        "n_missing_one_or_both_crystals": len(coords) - len(observed),
        "excluded_counts_among_observed_nonexclusive": dict(exclusions), "n_eligible": len(site_info),
    }
    return dict(coords), site_info, metadata
