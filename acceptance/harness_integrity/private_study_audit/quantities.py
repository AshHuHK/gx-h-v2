"""Recompute annotated coordinate quantities only from a signed quotation and a named deposited selection."""
import hashlib
import io
import json
import math
import re
import statistics

from Bio.PDB.MMCIF2Dict import MMCIF2Dict

from .reference import ACCESSION, chunks, rows


VALUE = re.compile(r"(?P<n>[+-]?\d+(?:\.\d+)?)\s*(?P<u>Å(?:\s*(?:²|\^?2))?|Å(?:²)?|"
                   r"angstroms?(?:\s*(?:squared|\^?2))?|nm(?:\^?2|²)?|A(?:\^2|²|2))", re.I)
B_VALUE = re.compile(r"(?:B[ -]?(?:factor|value)|B\s*因[子素])[^.。\n]{0,45}?(?<!\w)\d+(?:\.\d+)?", re.I)
DISTANCE_VALUE = re.compile(r"(?:distance|separation|距离|距離).{0,40}?(?<!\w)\d+(?:\.\d+)?", re.I)


def atoms(raw, selection):
    required = {"model", "chain", "numbering", "positions", "atoms", "alt_ids"}
    if not required <= set(selection) or selection["numbering"] not in {"full", "author", "label"}:
        raise ValueError("need explicit model, author chain, numbering, positions, atom names and alt IDs")
    if not all(selection[k] for k in ("positions", "atoms", "alt_ids")):
        raise ValueError("empty selector")
    cif = MMCIF2Dict(io.StringIO(raw.decode()))
    maps = {}
    for acc, chains, lo, hi, dblo, dbhi in rows(cif, "_struct_ref_seq",
            "pdbx_db_accession pdbx_strand_id seq_align_beg seq_align_end db_align_beg db_align_end"):
        if acc == ACCESSION and int(hi)-int(lo) == int(dbhi)-int(dblo):
            for c in chains.split(","):
                maps[c.strip()] = int(lo), int(hi), int(dblo)
    out = []
    for grp, model, chain, label, author, ins, res, atom, el, alt, occ, b, x, y, z in rows(cif, "_atom_site",
            "group_PDB pdbx_PDB_model_num auth_asym_id label_seq_id auth_seq_id pdbx_PDB_ins_code label_comp_id "
            "label_atom_id type_symbol label_alt_id occupancy B_iso_or_equiv Cartn_x Cartn_y Cartn_z"):
        if grp != "ATOM" or not label.isdigit() or model != str(selection["model"]) or chain != selection["chain"]:
            continue
        if float(occ) <= 0 or alt not in selection["alt_ids"] or ins not in selection.get("insertion_codes", [".", "?"]):
            continue
        if selection["atoms"] == ["heavy"]:
            if el.upper() in {"H", "D", "T"}:
                continue
        elif atom not in selection["atoms"]:
            continue
        lo, hi, dblo = maps.get(chain, (1, 0, 0))
        full = int(label) - lo + dblo if lo <= int(label) <= hi else None
        number = {"full": full, "author": int(author), "label": int(label)}[selection["numbering"]]
        if number in selection["positions"]:
            out.append((chain, number, res, atom, alt, float(b), tuple(map(float, (x, y, z)))))
    if not out:
        raise ValueError("no positive-occupancy matching coordinates in the specified model")
    return out


def recompute(raw, spec):
    left = atoms(raw, spec["left"])
    method = spec["method"]
    if method in {"mean_b", "median_b"}:
        values = [a[5] for a in left]
        result = statistics.mean(values) if method == "mean_b" else statistics.median(values)
        return result, "Å²", [len(left)]
    if method not in {"distance", "min_distance"}:
        raise ValueError("unrecognized quantity")
    right = atoms(raw, spec["right"])
    if method == "distance" and (len(left) != 1 or len(right) != 1):
        raise ValueError("point-to-point distance requires one resolved atom at each end")
    pairs = [math.dist(a[6], b[6]) for a in left for b in right
             if a[:5] != b[:5] and (a[4] == b[4] or "." in (a[4], b[4]))]
    if not pairs:
        raise ValueError("no compatible atom pair")
    return min(pairs), "Å", [len(left), len(right)]


def unit_name(value):
    value = (value.lower().replace(" ", "").replace("^", "").replace("²", "2")
             .replace("angstroms", "å").replace("angstrom", "å").replace("squared", "2").replace("Å", "å"))
    return value.replace("a2", "å2")


RESIDUE = re.compile(r"(?<![A-Za-z])(?:Ala|Arg|Asn|Asp|Cys|Gln|Glu|Gly|His|Ile|Leu|Lys|Met|Phe|"
                     r"Pro|Ser|Thr|Trp|Tyr|Val|[ARNDCQEGHILKMFPSTWYV])\s*(\d{1,4})(?!\d)", re.I)
ATOM = re.compile(r"(?<![A-Za-z0-9])(?:C[ABGDEZH](?:[123])?|N[DEHZ][12]?|O[DEGH][12]?|SG|SD|N|C|O)(?![A-Za-z0-9])")


def named_selection(passage, unit, public, reads, cited, seq):
    """Interpret only explicit atom/number/chain statements. Preserve ambiguity for human review."""
    entries = {entry for entry in re.findall(r"(?<![a-zA-Z0-9])[0-9][a-zA-Z0-9]{3}(?![a-zA-Z0-9])", passage.upper())
               if entry + ".cif" in public}
    chains = {c.upper() for c in re.findall(r"(?:\bchain\s+|链\s*|鏈\s*)([A-Za-z])\b", passage, re.I)}
    if len(entries) != 1 or len(chains) != 1:
        return None
    entry, chain = entries.pop(), chains.pop()
    numbering = next((v for k,v in ((r"UniProt|full.length|全[长長]","full"), (r"author|auth_seq_id|作者","author"),
                                     (r"label_seq_id|label numbering|标签|標籤","label")) if re.search(k,passage,re.I)),None)
    positions = [int(m.group(1)) for m in RESIDUE.finditer(passage)]
    names = [m.group(0) for m in ATOM.finditer(passage)]
    is_b = unit_name(unit).endswith("2")
    if is_b and len(positions) == len(names) == 1 and re.search(r"B[ -]?(?:factor|value)|B\s*因[子素]",passage,re.I):
        method = "mean_b"
    elif not is_b and len(positions) == 2 and re.search(r"distance|separation|距离|距離|disul(?:f|ph)ide|二硫", passage,re.I):
        if (len(names) == 0 and re.search(r"disul(?:f|ph)ide|二硫",passage,re.I)
                and len(re.findall(r"(?:Cys|(?<![a-z])C)\d",passage,re.I)) == 2):
            names = ["SG", "SG"]
        if len(names) != 2:
            return None
        method = "distance"
    else:
        return None
    if not numbering:
        # Infer equivalence only when the author, label and UniProt columns all coincide for every named site.
        sites = public[entry+".cif"]["geometry"]["resolved_sites"].get(chain,{})
        if not all(n in sites and sites[n]["author"] == sites[n]["label"] == n for n in positions):
            return None
        numbering = "full"
    if re.search(r"(?:alt(?:loc)?|model)\s+[A-Za-z0-9]|(?:model|模型)\s*[2-9]", passage, re.I):
        return None
    raw = public[entry+".cif"]["raw"]
    cif = MMCIF2Dict(io.StringIO(raw.decode()))
    if set(cif["_atom_site.pdbx_PDB_model_num"]) != {"1"}:
        return None
    all_alts = sorted(set(cif["_atom_site.label_alt_id"]))
    selectors = [dict(model=1, chain=chain, numbering=numbering, positions=[n], atoms=[atom], alt_ids=all_alts)
                 for n,atom in zip(positions,names)]
    if any(len(atoms(raw,s)) != 1 for s in selectors):
        return None
    # Use the one read that includes this deposition. Exact atom/report rows are checked again before verification.
    matching = {r["ref"] for r in reads if r["ref"] in cited and r["read"]["seq"] < seq and r["public"] == entry+".cif"}
    return dict(entry=entry, method=method, left=selectors[0],
                **({"right":selectors[1]} if len(selectors)==2 else {}),
                read_ref=matching.pop() if len(matching)==1 else None)


def measured_statements(statements, specs, public, readings, study):
    remarks = []
    for ref, fragments, cited, seq in statements:
        for text in fragments:
            for sentence in chunks(text):
                amounts = list(VALUE.finditer(sentence))
                if not amounts and not (B_VALUE.search(sentence) or DISTANCE_VALUE.search(sentence)):
                    continue
                if not amounts:
                    remarks.append({"adopted_ref": ref, "passage": sentence, "status": "REVIEW",
                                    "missing": ["numeric quantity and unambiguous unit"]})
                    continue
                for ordinal, amount in enumerate(amounts):
                    note = {"adopted_ref": ref, "passage": sentence, "value_index": ordinal,
                            "reported": amount.group("n"), "unit": amount.group("u"), "status": "REVIEW"}
                    spec = next((item for item in specs if item.get("adopted_ref") == ref
                                 and item.get("passage") == sentence and item.get("value_index") == ordinal), None)
                    if spec and "region_metric" in spec:
                        read = next((r for r in readings if r["ref"] == spec.get("read_ref") and r["ref"] in cited
                                     and r["read"]["seq"] < seq and r.get("region", {}).get("state") == "VERIFIED"), None)
                        metric = spec["region_metric"]
                        reference = read.get("region", {}) if read else {}
                        value = reference.get("summary", {}).get(metric)
                        selection = reference.get("selection")
                        selection_hash = (hashlib.sha256(json.dumps(selection,sort_keys=True,ensure_ascii=False,
                            separators=(",",":")).encode()).hexdigest() if selection else None)
                        unit = unit_name(amount.group("u"))
                        want = "å2" if metric.endswith("_A2") else "å" if metric.endswith("_A") else None
                        scale = {"å":1,"å2":1,"nm":10,"nm2":100}.get(unit)
                        if (not read or value is None or not want or not scale or unit.endswith("2") != want.endswith("2")
                                or selection_hash != spec.get("selection_sha256")):
                            note["missing"] = ["matching signed region selection, actual named read, metric and unit"]
                        else:
                            written = amount.group("n")
                            places = len(written.split(".")[1]) if "." in written else 0
                            ok = abs(float(written)*scale-value) <= 0.5 * 10**(-places) * scale + 1e-8
                            note.update(status="VERIFIED" if ok else "CONTRADICTED", recomputed=value,
                                unit_recomputed="Å²" if want=="å2" else "Å", field=metric,
                                checked_read_row=read["ref"], selection=selection,
                                matches_at_reported_precision=ok)
                        remarks.append(note)
                        continue
                    if spec is None:
                        spec = named_selection(sentence, amount.group("u"), public, readings, cited, seq)
                    if spec is None:
                        note["missing"] = ["specified deposition, atom selection and measurement read"]
                    else:
                        try:
                            record = public[spec["entry"].upper() + ".cif"]
                            original, unit, denominator = recompute(record["raw"], spec)
                            u = unit_name(amount.group("u"))
                            factor = {"å": 1, "å2": 1, "nm": 10, "nm2": 100}.get(u)
                            if factor is None or (u.endswith("2") != (unit == "Å²")):
                                raise ValueError("reported unit does not match the measure")
                            written = amount.group("n")
                            decimals = len(written.split(".")[1]) if "." in written else 0
                            tolerance = 0.5 * 10**(-decimals) * factor + 1e-8
                            pass_num = abs(float(written) * factor - original) <= tolerance
                            read = next((r for r in readings if r["ref"] == spec.get("read_ref") and r["ref"] in cited
                                         and r["read"]["seq"] < seq and r["public"] == spec["entry"].upper()+".cif"), None)
                            note.update(recomputed=original, unit_recomputed=unit, atom_counts=denominator,
                                        original_sha256=record["sha256"], selected_method=spec["method"],
                                        left=spec["left"], right=spec.get("right"), matches_at_reported_precision=pass_num)
                            # Only the typed deposited sulfur-distance record supplies a complete, independently
                            # checkable atom selection. Other numeric output contracts receive explicit review.
                            verified_row = None
                            if read and spec["method"] == "distance" and unit == "Å":
                                obj = study.doc(read["ref"])
                                for link in obj.get("disulfides", []):
                                    ends = link.get("partners", [])
                                    if len(ends) != 2 or link.get("type") != "disulf":
                                        continue
                                    measured = link.get("deposited_distance_A")
                                    match = lambda end,sel: (sel["numbering"] == "author" and sel["atoms"] == ["SG"]
                                        and sel["model"] == 1 and end.get("label_atom_id") == "SG"
                                        and end.get("model_1_atom_observed") is True and end.get("auth_asym_id") == sel["chain"]
                                        and [int(end["auth_seq_id"])] == sel["positions"]
                                        and set(end.get("model_1_atom_alt_ids",[])).issubset(sel["alt_ids"]))
                                    if measured not in (None, ".", "?") and any(match(a,spec["left"]) and match(b,spec["right"])
                                            for a,b in (ends, list(reversed(ends)))):
                                        if abs(float(measured) - float(written)*factor) <= tolerance:
                                            verified_row = link.get("id")
                            note.update(read_ref=read["ref"] if read else None, checked_read_row=verified_row,
                                        status=("CONTRADICTED" if not pass_num else "VERIFIED" if verified_row else "REVIEW"))
                            if pass_num and not verified_row:
                                note["missing"] = ["same atom selection and unit in an actually read named output"]
                        except (KeyError, TypeError, ValueError) as exc:
                            note["missing"] = [str(exc)]
                    remarks.append(note)
    return remarks
