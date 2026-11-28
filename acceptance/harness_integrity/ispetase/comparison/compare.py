"""Recalculate the archived comparison of five chains from three published IsPETase structures.

From the repository root (Biopython 1.88, NumPy 1.26.4):
  .venv/bin/python -B acceptance/harness_integrity/ispetase/comparison/compare.py --output /tmp/ispetase.json

--sources also accepts an uncompressed directory containing the same three .cif files.
The 'utc' field is the time of calculation and changes on replay.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import sha256
import importlib.util
from itertools import combinations, groupby
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import Bio
from Bio.Data.PDBData import protein_letters_3to1
from Bio.PDB.MMCIF2Dict import MMCIF2Dict
from Bio.PDB.qcprot import QCPSuperimposer
import numpy as np


HERE = Path(__file__).resolve().parent
ASSAY = Path("gx-h/plugins/installed/org.gx.archival-fold-calibration/1.0.0/job-scripts/score.py")
ASSAY_SHA256 = "1f69a4b3a13c319e25df7baff7afeebf772da41eecbf2921e1492d5242f52e4f"
ENTRIES = ("5XG0", "5XJH", "6EQE")


def intervals(numbers):
    """Express a sorted integer set as inclusive contiguous intervals."""
    groups = groupby(enumerate(sorted(numbers)), key=lambda item: item[1] - item[0])
    result = []
    for _, group in groups:
        values = [n for _, n in group]
        result.append([values[0], values[-1]])
    return result


def rows(cif, category, columns):
    return zip(*(cif[category + "." + key] for key in columns.split()), strict=True)


def read_chain_positions(cif):
    positions = defaultdict(lambda: defaultdict(list))
    columns = ("pdbx_PDB_model_num label_entity_id label_asym_id auth_asym_id label_seq_id "
               "label_comp_id label_atom_id type_symbol label_alt_id occupancy Cartn_x Cartn_y Cartn_z")
    for model, entity, chain, author_chain, seq, residue, atom, element, alt, occ, x, y, z in rows(cif, "_atom_site", columns):
        if model != "1" or entity != "1" or not seq.isdigit() or atom != "CA" or element != "C" or float(occ) <= 0:
            continue
        assert chain == author_chain
        positions[chain][int(seq)].append((float(occ), alt, residue, np.array([x, y, z], dtype=float)))
    return positions


def two_fits(points_a, points_b, indices):
    ordered = sorted(indices)
    x = np.array([points_a[i] for i in ordered])
    y = np.array([points_b[i] for i in ordered])
    quaternion = QCPSuperimposer()
    quaternion.set(y, x)
    quaternion.run()
    x = x - x.mean(0)
    y = y - y.mean(0)
    u, _, vt = np.linalg.svd(x.T @ y)
    rotation = u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt
    rmsd = float(np.sqrt(((x @ rotation - y) ** 2).sum() / len(ordered)))
    difference = abs(rmsd - float(quaternion.get_rms()))
    assert difference < 1e-6
    return rmsd, difference


def compare(sources, assay, scratch):
    if sha256(assay.read_bytes()).hexdigest() != ASSAY_SHA256:
        raise ValueError("The coordinate assay differs from the archived implementation")
    spec = importlib.util.spec_from_file_location("mapped_agreement", assay)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    documents = {}
    paths = {}
    all_points = {}
    accession_to_label = {}
    alt_sites = {}
    canonical = {}
    for eid in ENTRIES:
        path = sources / (eid + ".cif")
        if not path.exists():
            path = scratch / path.name
            path.write_bytes(gzip.decompress((sources / (eid + ".cif.gz")).read_bytes()))
        paths[eid] = path
        cif = MMCIF2Dict(str(path))
        construct = "".join(cif["_entity_poly.pdbx_seq_one_letter_code_can"][0].split())
        reference = "".join(cif["_struct_ref.pdbx_seq_one_letter_code"][0].split())
        assert cif["_struct_ref.pdbx_db_accession"] == ["A0A0K8P6T7"]
        for num, letter in enumerate(reference, int(cif["_struct_ref.pdbx_align_begin"][0])):
            assert num not in canonical or canonical[num] == letter
            canonical[num] = letter
        by_chain = read_chain_positions(cif)
        tag_counts = Counter(rows(cif, "_struct_ref_seq_dif", "pdbx_pdb_strand_id details"))
        entry = {
            "file": path.name, "file_sha256": sha256(path.read_bytes()).hexdigest(),
            "citation_doi": cif["_citation.pdbx_database_id_DOI"][0], "experiment": cif["_exptl.method"][0],
            "space_group": cif["_symmetry.space_group_name_H-M"][0], "resolution_A": float(cif["_refine.ls_d_res_high"][0]),
            "r_work": float(cif["_refine.ls_R_factor_R_work"][0]), "r_free": float(cif["_refine.ls_R_factor_R_free"][0]),
            "entity_construct_length": len(construct), "chains": {},
        }
        columns = ("pdbx_strand_id seq_align_beg seq_align_end db_align_beg db_align_end "
                   "pdbx_auth_seq_align_beg pdbx_auth_seq_align_end")
        for chain, *bounds in rows(cif, "_struct_ref_seq", columns):
            begin, end, db_begin, db_end, author_begin, author_end = map(int, bounds)
            assert end - begin == db_end - db_begin == author_end - author_begin
            mapping = {n + begin - db_begin: n for n in range(db_begin, db_end + 1)}
            assert all(construct[label - 1] == canonical[n] for label, n in mapping.items())
            points = {}
            ambiguous = set()
            mismatches = 0
            for label, n in mapping.items():
                if label not in by_chain[chain]:
                    continue
                opts = sorted(by_chain[chain][label], key=lambda v: (-v[0], v[1]))
                assert len({opt[2] for opt in opts}) == 1
                mismatches += protein_letters_3to1[opts[0][2]] != canonical[n]
                if len(opts) > 1 or opts[0][1] not in (".", "?"):
                    ambiguous.add(n)
                points[n] = opts[0][3]
            assert mismatches == 0
            name = eid + ":" + chain
            all_points[name] = points
            accession_to_label[name] = {v: k for k, v in mapping.items()}
            alt_sites[name] = ambiguous
            entry["chains"][chain] = {
                "alignment_label_seq": [begin, end], "alignment_author_seq": [author_begin, author_end],
                "alignment_uniprot": [db_begin, db_end], "resolved_uniprot_calpha_count": len(points),
                "resolved_uniprot_intervals": intervals(points),
                "unobserved_mapped_intervals": intervals(set(range(db_begin, db_end + 1)) - points.keys()),
                "construct_tag_residues": tag_counts[chain, "expression tag"],
                "resolved_calpha_outside_uniprot_alignment": sum(k not in mapping for k in by_chain[chain]),
                "observed_accession_residue_mismatches": mismatches, "declared_aligned_sequence_mismatches": 0,
                "alternative_calpha_positions_in_mapped_region": len(ambiguous),
            }
        documents[eid] = entry
    assert len(canonical) == 290

    common = set.intersection(*(set(points) for points in all_points.values()))
    unambiguous = common - set.union(*alt_sites.values())
    pairs = []
    for a, b in combinations(all_points, 2):
        ea, ca = a.split(":")
        eb, cb = b.split(":")
        x, y = all_points[a], all_points[b]
        shared_rmsd, shared_delta = two_fits(x, y, common)
        maximal = set(x) & y.keys()
        maximal_rmsd, maximal_delta = two_fits(x, y, maximal)
        mapping = scratch / "mapping.json"
        strict_mapping = {
            "coordinate_system": "mmcif_label_seq_id_model_1", "prediction_chain": ca, "reference_chain": cb,
            "pairs": [[accession_to_label[a][i], accession_to_label[b][i]] for i in sorted(unambiguous)],
        }
        mapping.write_text(json.dumps(strict_mapping, separators=(",", ":")))
        observed = plugin.score(paths[ea], paths[eb], mapping)
        strict_rmsd, strict_delta = two_fits(x, y, unambiguous)
        assert observed["matched_positions"] == len(unambiguous)
        assert abs(strict_rmsd - observed["calpha_rmsd_A"]) < 1e-6
        pairs.append({
            "chains": [a, b], "same_deposition": ea == eb, "shared_mask_calpha_rmsd_A": round(shared_rmsd, 9),
            "pairwise_maximal_count": len(maximal), "pairwise_maximal_alignment_rmsd_A": round(maximal_rmsd, 9),
            "pairwise_maximal_intervals": intervals(maximal), "shared_unambiguous_assay_rmsd_A": round(observed["calpha_rmsd_A"], 9),
            "assay_match_count": observed["matched_positions"], "max_qcp_vs_svd_difference_A": max(shared_delta, maximal_delta, strict_delta),
        })
    return {
        "assessment": "Independent retrospective coordinate comparison of exactly three supplied industrial IsPETase X-ray depositions. Standalone local calculation.",
        "utc": datetime.now(timezone.utc).isoformat(), "materials": documents, "accession": "A0A0K8P6T7",
        "canonical_numbering": "UniProt position from each chain struct_ref_seq. Contiguous equal-length aligned segments validated against deposited reference sequence and observed monomer type.",
        "atom_selection": "Model 1, entity 1 polymer C-alpha carbon, occupancy >0. Highest occupancy C-alpha conformer, breaking ties by lexical alt ID. Tags omitted. No outlier rejection or B-factor weights.",
        "fit": "All unordered protein-chain pairs; arithmetic-center, equal-weight proper-rotation Kabsch SVD; independently checked with Biopython QCP to 1e-6 angstrom. Pairwise RMSD computed both on identical all-chain and pairwise maximal masks.",
        "versions": {"biopython": Bio.__version__, "numpy": np.__version__},
        "existing_assay": {
            "id": "mapped-structure-agreement@1", "source_relpath": str(ASSAY), "source_sha256": ASSAY_SHA256,
            "invocation": "Standalone call to installed score() on original mmCIFs plus explicit label-position pairs. Same global mask of uniquely located C-alphas for all pairs; its reader rejects any alternate site.",
            "evidence_class": "standalone CPU coordinate measurement, no native model turn or GX job",
        },
        "shared_all_chain_mask": {"count": len(common), "uniprot_intervals": intervals(common)},
        "shared_altloc_free_mask": {"count": len(unambiguous), "uniprot_intervals": intervals(unambiguous)},
        "pairs": pairs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, default=HERE.parent / "sources")
    parser.add_argument("--assay", type=Path, default=HERE.parents[3] / ASSAY)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as scratch:
        result = compare(args.sources, args.assay, Path(scratch))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
