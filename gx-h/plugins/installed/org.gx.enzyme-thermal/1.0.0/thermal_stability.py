"""Accession-linked BRENDA heat exposure records, independent of catalytic assays."""
import json
import re
import tarfile

# These are search classes. A stability record alone does not specify a substrate.
SEARCH_ECS = {
    32676: ("3.2.1.28",),
    33796: ("3.2.1.26", "3.2.1.48"),
    68797: ("3.2.1.20", "3.2.1.48"),
    28660: ("3.2.1.23",),
}
NUMBER = r"\d+(?:\.\d+)?"
DURATION = re.compile(rf"(?<![\w.])({NUMBER})\s*(min(?:utes?)?|h(?:ours?)?|days?)\b", re.I)
TEMP = re.compile(rf"(-?{NUMBER})\s*(?:°\s*C|degrees?\s+C(?:elsius)?)\b", re.I)
BOUND = r"(?:(at least|at most|more than|less than|over|above|below|about|approximately)\s+)?"
RELATIONS = {
    "at least": ">=", "at most": "<=", "more than": ">", "less than": "<",
    "over": ">", "above": ">", "below": "<", "about": "~", "approximately": "~",
}
LOST = re.compile(rf"(?:loses?\s+{BOUND}({NUMBER})%\s+of (?:the |its )?activity"
                  rf"|{BOUND}({NUMBER})% loss of (?:the |its )?activity)", re.I)
REMAINS = re.compile(rf"(?:retains?\s+{BOUND}({NUMBER})% of (?:its |the )?(?:initial )?activity"
                     rf"|{BOUND}({NUMBER})% (?:of (?:the |its )?activity )?(?:remaining|residual activity)"
                     rf"|percentage of activity is {BOUND}({NUMBER})%)", re.I)


def _sections(path, ecs):
    # The pinned 2026.1 snapshot pretty-prints each data[EC] as a separate object.
    wanted = {f'    "{ec}": {{'.encode(): ec for ec in ecs}
    with tarfile.open(path, "r|gz") as archive:
        member = archive.next()
        if member is None or member.name != "brenda_2026_1.json":
            raise ValueError("Expected the BRENDA 2026.1 JSON archive")
        with archive.extractfile(member) as stream:
            for line in stream:
                if not line.startswith(b'    "'):
                    continue
                ec = wanted.pop(line.rstrip(), None)
                if ec is None:
                    continue
                body = [b"{"]
                for line in stream:
                    if line.rstrip() in (b"    },", b"    }"):
                        break
                    body.append(line)
                record = json.loads(b"".join(body) + b"}")
                if record.get("id") != ec:
                    raise ValueError(f"BRENDA section differs from EC {ec}")
                yield record
                if not wanted:
                    return
    raise ValueError(f"BRENDA snapshot is missing expected EC sections {sorted(wanted.values())}")


def _residual(comment):
    # A single explicit retained/lost percentage is interpretable. Multiple
    # conditions, comparators or preparations stay in the verbatim source.
    if comment.count("%") != 1 or re.search(
        r"\b(?:whereas|but|while|respectively|versus|instead|not|nearly|almost|around|inactivation|stable|inactive)\b"
        r"|\b(?:complet(?:e|ely) loss|wild[- ]type.*mutant|mutant.*wild[- ]type)\b"
        r"|(?:[<>≤≥~±]|\d\s*(?:-|–|to|and|or)\s*\d)", comment, re.I
    ):
        return None, None
    for pattern, loss in ((LOST, True), (REMAINS, False)):
        match = pattern.search(comment)
        if match:
            if re.search(r"(?:more|less|higher|lower)\s+than\s*$", comment[:match.start()], re.I):
                return None, None
            groups = match.groups()
            for index in range(1, len(groups), 2):
                if groups[index] is None:
                    continue
                amount = float(groups[index])
                if amount > 100 and loss:
                    return None, None
                relation = RELATIONS.get((groups[index-1] or "").lower(), "=")
                if loss:
                    relation = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}.get(relation, relation)
                    amount = 100 - amount
                return amount, relation
    return None, None


def _exposure(source_value, comment):
    value = str(source_value or "")
    point = float(value) if re.fullmatch(rf"-?{NUMBER}", value) and value != "-999" else None
    # Do not collapse a temperature series, range, half-life, threshold, Tm,
    # time range, or inequality on incubation time to an exact hold.
    ambiguous = re.search(
        r"\b(?:half[- ]life|t1/2|t½|Tm|melting|respectively|whereas|while)\b"
        r"|\b(?:up to|above|below)\s*[,.]?$"
        r"|\b(?:up to|above|below|over|less than|more than|at least|at most|about|approximately)\s+\d+(?:\.\d+)?\s*[°Chmd]"
        r"|\d+(?:\.\d+)?\s*(?:-|–|to|or|and)\s*\d+(?:\.\d+)?\s*(?:min|h|d|°)"
        r"|\d+(?:\.\d+)?\s*(?:°?C|min(?:utes?)?|h(?:ours?)?|days?)\s+or\s+(?:lower|higher|longer|shorter|less|more)"
        r"|[<>≤≥~±]\s*\d+(?:\.\d+)?\s*(?:min|h|d|°)", comment, re.I)
    times = DURATION.findall(comment)
    temperatures = {float(t) for t in TEMP.findall(comment)}
    if point is None or ambiguous or len(times) != 1 or (temperatures and temperatures != {point}):
        return None, None
    amount, unit = times[0]
    minutes = float(amount) * {"m": 1, "h": 60, "d": 1440}[unit[0].lower()]
    return point, minutes


def _observation(doc, pos, row, accessions):
    comment = row.get("comment") or ""
    hold_c, minutes = _exposure(row.get("value"), comment)
    amount, relation = _residual(comment) if hold_c is not None else (None, None)
    ph_match = re.findall(rf"\bpH\s+({NUMBER})(?![\d.]|\s*(?:[-–±]|to\b|or\b|and\s+\d))", comment, re.I)
    ph = float(ph_match[0]) if len(ph_match) == 1 else None
    # Attribute pH to the heat treatment only when its own clause names the
    # incubation and buffer/pH. A free-standing pH may describe the readout.
    hold_ph = None
    if ph is not None and hold_c is not None and re.search(
        r"\b(?:pre[- ]?)?incubat(?:ed|ion)\b[^.;]*(?:\bpH\b)", comment, re.I
    ) and not re.search(r"\b(?:assay(?:ed)?|measured|readout|tested)\b", comment, re.I):
        hold_ph = ph
    pmids = sorted({str(ref["pmid"]) for k in row.get("references", [])
                    if (ref := doc.get("reference", {}).get(k, {})).get("pmid")})
    is_single = len(row.get("proteins", [])) == 1 and len(accessions) == 1
    if re.search(r"\bmutants?\b", comment, re.I):
        construct = "mutant or mixed preparations (see qualifier)"
    elif re.search(r"\brecombinant\b", comment, re.I):
        construct = "recombinant (see qualifier)"
    else:
        construct = "unspecified"
    no_detected = bool(re.fullmatch(
        r"(?:\d+(?:\.\d+)?\s*(?:min|h|days?),?\s*)?(?:no (?:residual )?activity (?:is |was )?(?:detected|detectable)|complete inactivation)\.?",
        comment.strip(), re.I))
    return {
        "source": "BRENDA", "snapshot": "BRENDA 2026.1", "ec": doc["id"],
        "source_record_id": f'{doc["id"]}/temperature_stability/{pos}',
        "source_accessions": sorted(accessions), "source_protein_ids": row.get("proteins", []),
        "source_temperature_text": row.get("value"), "source_qualifier": comment,
        "pmids": pmids, "pmid": pmids[0] if len(pmids) == 1 else None,
        "source_reference_ids": row.get("references", []),
        "attribution": "accession_linked_assay" if is_single else "grouped_local_proteins_or_accessions",
        "construct": construct, "sequence_verified": False, "sequence_sha256": None,
        "measurement_kind": "residual_activity" if relation is not None or no_detected else "thermal_stability",
        "qualitative_outcome": "no_detectable_activity_or_complete_inactivation" if no_detected else None,
        "temperature_c": None, "ph": ph, "hold_ph": hold_ph, "hold_temperature_c": hold_c, "hold_minutes": minutes,
        "residual_percent": amount if relation == "=" else None, "residual_relation": relation,
        "residual_bound_percent": amount if relation in (">", ">=", "<", "<=") else None,
        "residual_approximate_percent": amount if relation == "~" else None,
        "value": amount if relation == "=" else None, "unit": "%" if relation is not None else None,
        "substrate": None, "substrate_match": False, "reaction_match": False,
        "measured_preparation_hydrolysis_rate": False, "activity_at_assay_temperature": False,
    }


def search(path, rhea_id, candidates):
    """Return matching section records keyed by accession, including empty lists."""
    if rhea_id not in SEARCH_ECS:
        raise ValueError(f"Unsupported forward sugar reaction {rhea_id}")
    results = {accession: [] for accession in candidates}
    if not results:
        return results
    for doc in _sections(path, SEARCH_ECS[rhea_id]):
        for pos, row in enumerate(doc.get("temperature_stability", []), 1):
            accessions = set()
            for key in row.get("proteins", []):
                protein = doc.get("protein", {}).get(key, {})
                if (protein.get("source") or "").lower() in ("swissprot", "uniprot", "trembl"):
                    accessions.update(protein.get("accessions") or [])
            matches = results.keys() & accessions
            if matches:
                record = _observation(doc, pos, row, accessions)
                for accession in matches:
                    results[accession].append({**record, "accession": accession})
    return results
