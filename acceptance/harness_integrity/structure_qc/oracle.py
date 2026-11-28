"""Independent checks on published coordinate archives using PDB LINK, SEQRES and ATOM records."""
import json
from math import dist
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from acceptance.science_capabilities.structure_controls import verify as archive


def _structure(accession, source_hashes):
    cif = archive.MATERIALS / f"{accession}.cif"
    pdb = archive.MATERIALS / f"{accession}.pdb"
    hashes = {p.suffix[1:]: archive.digest(p) for p in (pdb, cif)}
    assert all(hashes[p.suffix[1:]] == source_hashes[p.name] for p in (pdb, cif))
    chains = {line[11] for line in pdb.read_text().splitlines() if line.startswith("SEQRES")}
    assert chains == {"A"}, "The independent archival reader selects deposited polymer chain A."
    chain, = chains
    sequence, models, links = archive.read_pdb(pdb)
    length = len(sequence)
    left, right = (1, "N"), (length, "C")
    declared = {(chain, *left), (chain, *right)} in links
    # Cross-check the deposited connection declaration in the primary mmCIF and in its PDB rendition.
    cif_data = archive.MMCIF2Dict(str(cif))
    assert cif_data["_entity_poly.pdbx_strand_id"] == [chain]
    ends = []
    for partner in (1, 2):
        names = [f"_struct_conn.ptnr{partner}_label_{field}" for field in ("asym_id", "seq_id", "atom_id")]
        ends.append([(c, int(n), a) for c, n, a in zip(*(cif_data[name] for name in names), strict=True)])
    terminal_ids = [key for key, kind, a, b in zip(cif_data["_struct_conn.id"], cif_data["_struct_conn.conn_type_id"],
                                                  *ends, strict=True)
                    if kind == "covale" and {a, b} == {(chain, *left), (chain, *right)}]
    assert len(terminal_ids) == int(declared)

    data = {"chain": chain, "deposited_positions": length, "models": len(models), "sha256": hashes,
            "declared_terminal_link": declared, "deposited_connection_ids": terminal_ids,
            "link_record_count": len(links), "observed_calpha_per_model": [], "terminal_distances_A": [],
            "missing_calpha_positions": [], "pdb_model_1_terminal_coordinates_A": None}
    for index, atoms in sorted(models.items()):
        present = {i for (i, atom) in atoms if atom == "CA"}
        data["observed_calpha_per_model"].append(len(present))
        data["missing_calpha_positions"].append(sorted(set(range(1, length + 1)) - present))
        value = None
        if left in atoms and right in atoms:
            value = dist(atoms[left], atoms[right])
            if index == 1:
                data["pdb_model_1_terminal_coordinates_A"] = {
                    f"{chain}:{sequence[p-1]}:{p}:{a}": atoms[p, a].tolist() for p, a in (left, right)}
        data["terminal_distances_A"].append(value)
    data["terminal_models_measurable"] = sum(d is not None for d in data["terminal_distances_A"])
    return data


def observations():
    sources = json.loads((archive.MATERIALS.parent / "sources.json").read_bytes())
    hashes = {Path(s["file"]).name: s["sha256"] for s in sources}
    records = {name: _structure(name, hashes) for name in ("6BEN", "1QYS")}
    macrocycle, crystal = records["6BEN"], records["1QYS"]
    assert macrocycle["deposited_connection_ids"] == ["covale2"]
    assert macrocycle["deposited_positions"] == 8 and macrocycle["models"] == macrocycle["terminal_models_measurable"] == 20
    assert macrocycle["observed_calpha_per_model"] == [8] * 20
    assert crystal["deposited_positions"] == 106 and crystal["observed_calpha_per_model"] == [92]
    assert crystal["missing_calpha_positions"] == [[1, 2, *range(95, 107)]]
    assert not crystal["declared_terminal_link"] and crystal["terminal_distances_A"] == [None]
    # Only reads immutable model and reference coordinates and recalculates SVD and quaternion fits on CPU.
    calibration = archive.prediction()
    runner = json.loads((archive.ROOT / "native_prediction/run.json").read_bytes())
    assert calibration["prediction_sha256"] == runner["files"]["published_top7_1qys_model.cif"]
    assert calibration["input_sha256"] == runner["files"]["input.json"]
    crystal["archived_prediction"] = calibration
    return records


if __name__ == "__main__":
    print(json.dumps(observations(), indent=2, allow_nan=False))
