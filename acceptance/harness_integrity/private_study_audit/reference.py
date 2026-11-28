"""Independent readout of specified public originals. No study state or product imports."""
import gzip
import hashlib
import io
import math
import re
import xml.etree.ElementTree as ET

from Bio.PDB.MMCIF2Dict import MMCIF2Dict
from Bio.PDB.vectors import Vector, calc_dihedral


ACCESSION = "A0A0K8P6T7"
PUBLIC = {
    "A0A0K8P6T7.txt": "73f96c7ca9b049fec3513dc9b7d6d2268c235ed37b05d72869b0a8dbbc0252c9",
    "PMC5727383.xml": "574f4188fcd19fa2020a5c98bd936157b1e6115a431a62818171cdcb1a501a0f",
    "PMC5785972.xml": "0a610951f53e53fd0f4c9beebdc1e69e0261c31c0ee68563bb16337875139c9e",
    "PMC5948967.xml": "cb911cfddd3c331d28b609785f492f4c0868a73e38d4399ec825da4201979b9b",
    "5XFZ.cif": "e2803d2724e9549c04adc2176cdc526fd20f6d8d83f0a6b63d96c0f9ee492d04",
    "5XH3.cif": "b36143112ef93eb4e01b1f2932bf4869cd147ba9b61ae16072c50e948e3cab04",
    "6ILW.cif": "05a39ad2490daea2a4bc4284f6e3bdbe6e038119999b6e64022534127950c284",
    "7QVH.cif": "389568ea6864af6d9a9b987ba1e814af17f10ab42fc172f9d0f91970a8a02d29",
    "5XG0.cif": "a5c0862be0d3b6305db7a493ca5b6cfa0f60c5c8042c8b918c250d0eb207a23f",
    "5XJH.cif": "4029b247f8e377c1e33176e722d6aaa8c1d146dbabaa09630da7087c486ea3f3",
    "6EQE.cif": "c7cbe5d225c3afed9e042b040adcc4514157f0ab4b9b2314783e68b6eded29ba",
}
SITES = {87: "TYR", 160: "SER", 161: "MET", 185: "TRP", 203: "CYS",
         206: "ASP", 237: "HIS", 239: "CYS", 273: "CYS", 289: "CYS"}
ONE = {"TYR": "Y", "SER": "S", "MET": "M", "TRP": "W", "CYS": "C", "ASP": "D", "HIS": "H"}
FEATURES = {
    "triad_S160": ((160,), r"catalytic (?:triad|tr[ií]ade)|催化三[联聯][体體]"),
    "triad_D206": ((206,), r"catalytic triad|催化三[联聯][体體]"),
    "triad_H237": ((237,), r"catalytic triad|催化三[联聯][体體]"),
    "oxyanion_Y87": ((87,), r"oxyanion|氧[阴陰][离離]子"),
    "oxyanion_M161": ((161,), r"oxyanion|氧[阴陰][离離]子"),
    "flexible_W185": ((185,), r"wobbl|flexib|multiple conform|rotamer|alternative conform|柔性|[摆擺]動|[摆擺]动|多[构構]象"),
    "disulfide_C203_C239": ((203, 239), r"disul(?:f|ph)ide|二硫[键鍵]"),
    "disulfide_C273_C289": ((273, 289), r"disul(?:f|ph)ide|二硫[键鍵]"),
    "signal_peptide": ((), r"signal(?: peptide)?|信[号號]肽|訊號[胜肽]+"),
}
FEATURES.update({f"numbering_{p}": ((), r"number|author|label|offset|编号|編號|偏移")
                 for p in ("5XG0", "5XJH", "6EQE")})


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def compact(text):
    return "".join(text.casefold().split())


def chunks(text):
    # Split an evidentiary assertion from a qualification about a different experimental endpoint.
    return (p.strip() for p in re.split(r"(?<=[.!?])\s+|[。；;]|\n{2,}|"
        r"[,]\s*(?:whereas|but|while|however)\s+|[，,](?=但|而固定化|仍不能|尚无法)", text, flags=re.I) if p.strip())


def contains_site(text, n, offset=0):
    name = SITES[n]
    return bool(re.search(r"(?<![a-z])(?:" + name + "|" + ONE[name] + r")[\s_()\-]*" +
                          str(n - offset) + r"(?!\d)", text, re.I))


def match_feature(field, text, offset=0):
    sites, role = FEATURES[field]
    if not re.search(role, text, re.I):
        return False
    if sites and re.search(r"(?:adjacent to|near|outside|excluded from).{0,15}(?:triad|oxyanion)|"
                           r"(?:triad|oxyanion).{0,12}(?:does not include|excludes)", text, re.I):
        return False
    if field == "signal_peptide":
        return bool(re.search(r"(?<!\d)1\s*(?:[-–—~～至到]|\.\.|to)\s*27(?!\d)", text, re.I))
    if field.startswith("numbering_"):
        entry = field.split("_", 1)[1]
        if entry not in text.upper():
            return False
        # Author positions differ from full-length numbering by 29 in 5XG0, zero in the other two.
        # Label_seq_id differs again and is never inferred from signal peptide cleavage.
        if entry == "5XG0":
            return bool(re.search(r"(?:(?:uniprot|canonical|full.length|全[长長]).{0,10}(?:author|作者).{0,6}\+\s*29|"
                                  r"add 29 to (?:its |the )?author|作者.{0,6}加\s*29.{0,10}全[长長])", text, re.I)
                        or (contains_site(text, 160) and contains_site(text, 160, 29))
                        or (contains_site(text, 185) and contains_site(text, 185, 29)))
        return bool(re.search(r"(?:auth(?:or)?|作者).{0,45}(?:match|same|equal|coincid|identical|unchanged|"
                              r"unshifted|\+\s*0|一致|相同|零偏移)|(?:same|identical|一致).{0,30}(?:auth|作者)",
                              text, re.I))
    return all(contains_site(text, n, offset) for n in sites)


def rows(cif, group, keys):
    return zip(*(cif[group + "." + key] for key in keys.split()), strict=True)


def coordinates(raw):
    cif = MMCIF2Dict(io.StringIO(raw.decode()))
    entry = cif["_entry.id"][0]
    ranges = {}
    for accession, chains, lo, hi, dblo, dbhi in rows(cif, "_struct_ref_seq",
            "pdbx_db_accession pdbx_strand_id seq_align_beg seq_align_end db_align_beg db_align_end"):
        lo, hi, dblo, dbhi = map(int, (lo, hi, dblo, dbhi))
        if accession == ACCESSION and hi - lo == dbhi - dblo:
            for chain in chains.split(","):
                ranges[chain.strip()] = (lo, hi, dblo)
    atoms = {}
    sites = {}
    for group, model, ca, label, auth, res, atom, alt, occ, x, y, z in rows(cif, "_atom_site",
            "group_PDB pdbx_PDB_model_num auth_asym_id label_seq_id auth_seq_id label_comp_id "
            "label_atom_id label_alt_id occupancy Cartn_x Cartn_y Cartn_z"):
        if group != "ATOM" or model != "1" or ca not in ranges or not label.isdigit():
            continue
        lo, hi, dblo = ranges[ca]
        i = int(label)
        full = i - lo + dblo
        if lo <= i <= hi and full in SITES and float(occ) > 0:
            atoms[ca, full, atom, alt] = tuple(map(float, (x, y, z)))
            if atom == "CA":
                sites.setdefault(ca, {})[full] = {"label": i, "author": int(auth), "residue": res}
    links = []
    for kind, a, sa, b, sb, atom1, atom2 in rows(cif, "_struct_conn",
            "conn_type_id ptnr1_auth_asym_id ptnr1_label_seq_id ptnr2_auth_asym_id ptnr2_label_seq_id "
            "ptnr1_label_atom_id ptnr2_label_atom_id"):
        if kind != "disulf" or a != b or a not in ranges or (atom1, atom2) != ("SG", "SG"):
            continue
        lo, _, dblo = ranges[a]
        first, second = sorted((int(sa) - lo + dblo, int(sb) - lo + dblo))
        distances = [math.dist(x, y)
                     for (c, n, atom, alt), x in atoms.items() if (c, n, atom) == (a, first, "SG")
                     for (c2, n2, atom2, alt2), y in atoms.items()
                     if (c2, n2, atom2) == (a, second, "SG") and (alt == alt2 or "." in (alt, alt2))]
        if distances:
            links.append(dict(chain=a, pair=[first, second], sulfur_distance_A=round(min(distances), 3)))
    angles = []
    for chain in sorted(sites):
        alts = {k[3] for k in atoms if k[:2] == (chain, 185)} - {"."}
        for alt in sorted(alts or {"."}):
            angle = {"chain": chain, "alt": alt}
            for torsion, names in (("chi1_deg", ("N", "CA", "CB", "CG")),
                                   ("chi2_deg", ("CA", "CB", "CG", "CD1"))):
                xyz = [atoms.get((chain, 185, atom, alt), atoms.get((chain, 185, atom, "."))) for atom in names]
                if all(xyz):
                    angle[torsion] = round(math.degrees(calc_dihedral(*(Vector(p) for p in xyz))), 2)
            if "chi2_deg" in angle:
                angles.append(angle)
    return {"entry": entry, "resolved_sites": sites, "disulfides": links, "trp185": angles}


def coordinate_rows(raw, entry):
    """Retain deposited single-row witnesses privately for paginated CIF reads."""
    cif = MMCIF2Dict(io.StringIO(raw.decode()))
    witnesses = []
    fields = [k for k in cif if k.startswith("_atom_site.")]
    for values in zip(*(cif[k] for k in fields), strict=True):
        a = {k.split(".", 1)[1]: v for k, v in zip(fields, values)}
        if a["pdbx_PDB_model_num"] != "1" or a["label_atom_id"] != "CA" or float(a["occupancy"]) <= 0:
            continue
        chain = a["auth_asym_id"]
        for n, site in entry["resolved_sites"].get(chain, {}).items():
            if str(site["label"]) == a["label_seq_id"] and site["residue"] == a["label_comp_id"]:
                witnesses.append((compact(" ".join(values)), chain, n, site))
    return witnesses


def references(directories):
    records, issues = {}, {}
    for name, expected in PUBLIC.items():
        choices = [d / filename for d in directories for filename in (name, name + ".gz", name + ".txt")]
        path = next((candidate for candidate in choices if candidate.is_file()), None)
        if path is None:
            issues[name] = "original missing"
            continue
        raw = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
        if sha(raw) != expected:
            issues[name] = "original SHA-256 disagrees with the archived public version"
            continue
        if name.endswith(".cif"):
            geometry = coordinates(raw)
            records[name] = {"geometry": geometry, "raw_rows": coordinate_rows(raw, geometry),
                             "raw": raw, "sha256": expected}
        else:
            text = raw.decode() if name.endswith(".txt") else " ".join(ET.fromstring(raw).itertext())
            records[name] = {"text": text, "sha256": expected}
    return records, issues
