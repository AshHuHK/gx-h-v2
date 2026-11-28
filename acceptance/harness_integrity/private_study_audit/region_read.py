"""Check the actually selected coordinates for a delivered regional analysis using public atom rows."""
from collections import defaultdict
import hashlib
import io
import json
import math
import statistics

from Bio.PDB.MMCIF2Dict import MMCIF2Dict

from .reference import rows, sha


def agrees(expected, reported):
    if isinstance(expected, (float, int)) and not isinstance(expected, bool):
        return type(reported) in (int,float) and math.isclose(expected,reported,rel_tol=1e-7,abs_tol=1e-6)
    return expected == reported


def check(raw, report, submitted):
    selection = report.get("selection") or {}
    result = {"state":"MISMATCH","selection":selection,"rows":[],"summary":{},"mismatches":[]}
    if not submitted or selection != submitted or sha(raw) != report.get("input_sha256"):
        result["mismatches"].append("selection in Job admission or original coordinate bytes")
        return result
    digest = hashlib.sha256(json.dumps(selection,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    cif = MMCIF2Dict(io.StringIO(raw.decode()))
    if (selection.get("entry") != cif["_entry.id"][0] or report.get("entry") != selection["entry"]
            or report.get("model") != 1 or report.get("chain") != selection.get("chain")
            or report.get("selection_sha256") != digest):
        result["mismatches"].append("entry, chain, model or selection hash")
        return result
    atom_map = defaultdict(list)
    all_heavy = defaultdict(set)
    for rec, model, chain, n, authchain, auth, res, atom, elem, alt, occ, b, x,y,z in rows(cif, "_atom_site",
        "group_PDB pdbx_PDB_model_num label_asym_id label_seq_id auth_asym_id auth_seq_id label_comp_id label_atom_id "
        "type_symbol label_alt_id occupancy B_iso_or_equiv Cartn_x Cartn_y Cartn_z"):
        if not n.isdigit() or model != "1" or chain != selection["chain"] or elem in {"H","D","T"} or float(occ) <= 0:
            continue
        atom_map[int(n), atom].append({"res":res,"auth_asym_id":authchain,"auth_seq_id":auth,
            "alt":alt,"occ":float(occ),"b":None if b in {"?","."} else float(b),"xyz":tuple(map(float,(x,y,z)))})
        all_heavy[int(n)].add((atom,alt))
    diffraction = any("DIFFRACTION" in m.upper() for m in cif["_exptl.method"])
    scheme = {int(n):res for chain,n,res in rows(cif,"_pdbx_poly_seq_scheme","asym_id seq_id mon_id")
              if chain == selection["chain"]}
    def mean_b(atoms):
        if not diffraction or not atoms or any(a["b"] is None for a in atoms):
            return None
        return sum(a["b"]*a["occ"] for a in atoms)/sum(a["occ"] for a in atoms)
    def median(values):
        values = [v for v in values if v is not None]
        return statistics.median(values) if values else None
    def identity(loc, emitted, atoms):
        n=loc["label_seq_id"]
        if emitted.get("label_seq_id") != n or emitted.get("mon_id") != scheme.get(n) or scheme.get(n) != loc["comp_id"]:
            return False
        if atoms:
            author = emitted.get("atom_site_author") or {}
            if any(str(author.get(k)) != atoms[0][k] for k in ("auth_asym_id","auth_seq_id")):
                return False
        return True
    ref_sel=selection.get("reference_atoms", [])
    ref_out=report.get("reference_atoms", [])
    region=selection.get("region", [])
    data=report.get("region_positions", [])
    if not region or len(region)!=len(data) or len(ref_sel)!=len(ref_out):
        result["mismatches"].append("number of requested and returned selections")
        return result
    reference_sites=[]
    for loc, out in zip(ref_sel,ref_out):
        av=atom_map[loc["label_seq_id"],loc["atom_id"]]
        reference_sites.append(av)
        if not identity(loc,out,av) or out.get("atom_id")!=loc["atom_id"] or len(av)!=len(out.get("observed_sites",())):
            result["mismatches"].append("reference atom identity or coverage")
    for loc,out in zip(region,data):
        n=loc["label_seq_id"]
        ca=atom_map[n,"CA"]
        alts=sorted({a for _,a in all_heavy[n]}-{".","?"})
        distances=[]
        for named in reference_sites:
            compatible=[math.dist(a["xyz"],b["xyz"]) for a in ca for b in named
                if "?" not in (a["alt"],b["alt"]) and ("." in (a["alt"],b["alt"]) or a["alt"]==b["alt"])]
            distances.append(min(compatible,default=None))
        nearest=min(distances) if distances and None not in distances else None
        actual=[d["distance_A"] if d is not None else None for d in out.get("reference_distances", [])]
        observed=identity(loc,out,ca) and list(sorted({a for a,_ in all_heavy[n]}))==out.get("positive_occupancy_heavy_atom_names")
        if (not observed or out.get("named_alt_ids") != alts or not agrees(mean_b(ca),out.get("ca_b_A2"))
                or len(ca)!=len(out.get("ca_sites",[])) or len(distances)!=len(actual)
                or not all(agrees(a,b) for a,b in zip(distances,actual))
                or not agrees(nearest,out.get("nearest_reference_distance_A"))):
            result["mismatches"].append(f"selected label {n}, including atom names, alt IDs, occupancy-weighted B or distances")
        result["rows"].append(dict(label=n,residue=scheme[n],author=out.get("atom_site_author"),
            ca_b_A2=mean_b(ca), heavy_atom_names=sorted({a for a,_ in all_heavy[n]}), named_alt_ids=alts,
            nearest_distance_A=nearest, distances_A=distances, ca_observed=bool(ca)))
    checked=result["rows"]
    chain_values=[mean_b(atom_map[n,"CA"]) for n in scheme]
    region_b=median([r["ca_b_A2"] for r in checked])
    chain_b=median(chain_values)
    distances=[r["nearest_distance_A"] for r in checked if r["nearest_distance_A"] is not None]
    result["summary"]=dict(region_declared=len(region),region_observed=sum(bool(r["heavy_atom_names"]) for r in checked),
        region_ca_observed=sum(r["ca_observed"] for r in checked),region_b_observed=sum(r["ca_b_A2"] is not None for r in checked),
        region_alt_positions=sum(bool(r["named_alt_ids"]) for r in checked),reference_requested=len(ref_sel),
        reference_observed=sum(bool(a) for a in reference_sites),chain_declared=len(scheme),
        chain_b_observed=sum(v is not None for v in chain_values), region_ca_b_median_A2=region_b,chain_ca_b_median_A2=chain_b,
        region_minus_chain_ca_b_A2=region_b-chain_b if region_b is not None and chain_b is not None else None,
        distance_observed=len(distances),min_nearest_reference_A=min(distances,default=None),median_nearest_reference_A=median(distances))
    for name,value in result["summary"].items():
        if not agrees(value,report.get(name)):
            result["mismatches"].append(name)
    result["state"]="VERIFIED" if not result["mismatches"] else "MISMATCH"
    return result
