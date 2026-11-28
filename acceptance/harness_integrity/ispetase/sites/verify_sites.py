"""Cross-check two published triad annotations against three archived coordinate deposits."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from Bio.PDB.MMCIF2Dict import MMCIF2Dict


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_statement(path, expression):
    provenance = json.loads(path.with_name(path.stem + "-origin.json").read_bytes())
    if digest(path) != provenance["sha256"]:
        raise ValueError(f"Archived XML digest differs for {path.name}")
    article = ET.parse(path)
    doi = article.findtext(".//article-id[@pub-id-type='doi']")
    if doi != provenance["doi"]:
        raise ValueError(f"Article DOI differs for {path.name}")
    for index, paragraph in enumerate(article.findall(".//body//p"), 1):
        text = " ".join("".join(paragraph.itertext()).split())
        match = re.search(expression, text)
        if match:
            return {
                "doi": doi,
                "pmcid": path.stem, "xml_sha256": digest(path), "body_paragraph": index,
                "matched_text": match.group(), "author_positions": dict(zip(("SER", "HIS", "ASP"), map(int, match.groups()))),
            }
    raise ValueError(f"Published annotation missing from {path.name}")


def rows(data, prefix, keys):
    return zip(*(data[f"_{prefix}.{key}"] for key in keys), strict=True)


def verify(directory):
    declarations = [
        read_statement(directory / "PMC5727383.xml", r"catalytic triad S(\d+)-H(\d+)-D(\d+)"),
        read_statement(directory / "PMC5785972.xml", r"Ser(\d+), His(\d+), and Asp(\d+) form a catalytic triad"),
    ]
    full_positions = declarations[1]["author_positions"]
    manifest = json.loads((Path(__file__).resolve().parents[1] / "materials.json").read_bytes())
    chains = []
    for source in manifest["coordinate_sources"]:
        entry = source["entry"]
        path = directory / (entry + ".cif")
        if digest(path) != source["sha256"]:
            raise ValueError(f"Archive digest differs for {entry}")
        data = MMCIF2Dict(str(path))
        atoms = {(chain, int(label), int(author), amino, atom)
                 for model, typ, chain, label, author, amino, atom in rows(data, "atom_site", (
                     "pdbx_PDB_model_num", "group_PDB", "auth_asym_id", "label_seq_id", "auth_seq_id",
                     "label_comp_id", "label_atom_id")) if model == "1" and typ == "ATOM" and label.isdigit()}
        for accession, chain, label_start, label_end, db_start, db_end, author_start, author_end in rows(
                data, "struct_ref_seq", ("pdbx_db_accession", "pdbx_strand_id", "seq_align_beg", "seq_align_end",
                "db_align_beg", "db_align_end", "pdbx_auth_seq_align_beg", "pdbx_auth_seq_align_end")):
            if accession != "A0A0K8P6T7":
                continue
            if len({int(label_end)-int(label_start), int(db_end)-int(db_start), int(author_end)-int(author_start)}) != 1:
                raise ValueError("A gapped alignment needs an explicit residue map")
            sites = {}
            for amino, canonical in full_positions.items():
                if not int(db_start) <= canonical <= int(db_end):
                    raise ValueError(f"{entry} lacks mapped {amino}")
                label = int(label_start) + canonical - int(db_start)
                author = int(author_start) + canonical - int(db_start)
                if (chain, label, author, amino, "CA") not in atoms:
                    raise ValueError(f"Unresolved or mismatched {entry} {chain} residue {author}")
                for statement in declarations:
                    if statement["doi"] == source["publication_doi"] and statement["author_positions"][amino] != author:
                        raise ValueError("The published author numbering disagrees with the deposit")
                sites[amino] = {"uniprot": canonical, "label": label, "author": author}
            chains.append({"entry": entry, "sha256": source["sha256"], "accession": accession, "chain": chain, "sites": sites})
    if {row["entry"] for row in chains} != {row["entry"] for row in manifest["coordinate_sources"]}:
        raise ValueError("A deposit has no aligned chain")
    return {"method": "Matched JATS annotations, deposition alignment and model-1 C-alpha identity",
            "publications": declarations, "observed_chains": chains,
            "scope": "Deposited coordinates and published catalytic-site identity. Clearance and immobilized activity need separate measurements."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public_source_directory", type=Path)
    result = verify(parser.parse_args().public_source_directory)
    print(json.dumps(result, indent=2, allow_nan=False))
