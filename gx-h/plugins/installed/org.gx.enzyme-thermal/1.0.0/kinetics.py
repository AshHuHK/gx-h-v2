"""Read accession-linked, condition-specific observations from the frozen assay archive."""
from collections import Counter
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3


# Names on the two sides of each forward Rhea 142 entry. Generic lactose and
# unresolved product anomers can support hydrolysis without identifying this exact reaction.
REACTIONS = {
    32676: ({"alpha,alpha-trehalose"}, {"trehalose"}, {"alpha-d-glucose": 1, "beta-d-glucose": 1}),
    33796: ({"sucrose"}, set(), {"alpha-d-glucose": 1, "beta-d-fructose": 1}),
    68797: ({"maltose", "d-maltose"}, set(), {"alpha-d-glucose": 1, "d-glucose": 1}),
    28660: ({"beta-lactose", "beta-d-lactose"}, {"lactose"}, {"beta-d-galactose": 1, "beta-d-glucose": 1}),
}
NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
# Restrict extraction to an explicit, single paired assay-condition statement.
CONDITIONS = re.compile(rf"(?:^|,\s*)(?:at\s+)?pH\s+({NUMBER})\s+(?:and|at)\s+({NUMBER})\s*°C\s*\.?$", re.I)
BRENDA_VALUE = re.compile(rf"({NUMBER})(?:\s+\{{([^{{}}]+)\}})?")
SABIO_PARAMETERS = {"kcat", "vmax", "specific activity", "km", "kcat/km", "ki", "ic50"}
RATE_KINDS = {"kcat", "vmax", "specific activity"}
HOMOMER = re.compile(r"\(([A-Z0-9]+)\)\*([1-9]\d*)")
HEAT_TREATMENT = re.compile(r"residual activity|remaining activity|after (?:heat|incubat)|pre[- ]?incubat|heat[- ]treated", re.I)


def _name(value):
    return (value or "").strip().lower().replace("α", "alpha").replace("β", "beta")


def _number(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def _point(field):
    field = field or {}
    start = _number(field.get("start_value"))
    end = field.get("end_value")
    return start if end is None or end == start else None


def _citations(rows):
    pmids = sorted({str(r.get("pubmed_id") or r.get("pmid")) for r in rows
                    if r and (r.get("pubmed_id") or r.get("pmid"))})
    dois = sorted({r["doi"] for r in rows if r and r.get("doi")})
    return {"pmid": pmids[0] if len(pmids) == 1 else None, "pmids": pmids,
            "doi": dois[0] if len(dois) == 1 else None, "dois": dois}


def _participants(reaction, role):
    quantities = Counter()
    for item in reaction.get("species", []):
        if item.get("role") == role:
            key = _name((item.get("compound") or {}).get("name"))
            try:
                amount = float(item["stoch_value"])
            except (TypeError, ValueError, KeyError):
                amount = 0
            quantities[key] += amount
    return quantities


def _reaction_match(reaction, rhea_id):
    exact, generic, expected_products = REACTIONS[rhea_id]
    left = _participants(reaction, "Substrate")
    right = _participants(reaction, "Product")
    sugar = (exact | generic).intersection(left)
    if len(sugar) != 1:
        return None, "substrate_mismatch"
    substrate = next(iter(sugar))
    if left != {substrate: 1, "h2o": 1}:
        return substrate, "reactants_or_stoichiometry_differ"
    if substrate in exact and right == expected_products:
        return substrate, "directed_reaction_supported"
    # Ignore anomer labels here solely to keep informative, less specific hydrolysis results.
    sugars = Counter()
    for compound, quantity in right.items():
        sugars[compound.removeprefix("alpha-").removeprefix("beta-")] += quantity
    expected = Counter()
    for compound, quantity in expected_products.items():
        expected[compound.removeprefix("alpha-").removeprefix("beta-")] += quantity
    if sugars != expected:
        return substrate, "products_or_stoichiometry_differ"
    for compound, quantity in right.items():
        if compound.startswith(("alpha-", "beta-")):
            generic_product = compound.split("-", 1)[1]
            if quantity > expected_products.get(compound, 0) + expected_products.get(generic_product, 0):
                return substrate, "product_stereochemistry_differs"
    return substrate, "substrate_hydrolysis_only"


def _sabio(row, rhea_id):
    conditions = row["experimental_conditions"]
    env_temp = conditions.get("envvar_temperature") or {}
    temperature = _point(env_temp)
    if env_temp.get("unit") not in {"°C", "C", "Celsius"}:
        temperature = None
    description = row["enzyme_description"]
    annotation = description.get("mutant_spec")
    wildtype = description.get("wildtype")
    substrate, identity = _reaction_match(row["reaction"], rhea_id)
    general = row["general"]
    # SABIO sometimes lists both the monomer accession and its "(AC)*N" assembly.
    # A second distinct subunit, an unspecified assembly or a mutation remains ambiguous.
    protein_forms = row["accessions"]
    subunits = set()
    for form in protein_forms:
        match = HOMOMER.fullmatch(form)
        subunits.add(match[1] if match else form)
    accession_linked = row["attribution"] == "accession_linked_assay"
    if len(subunits) == 1 and len(protein_forms) > 1 and subunits.issubset(protein_forms):
        accession_linked = True
    wildtype_single = (wildtype == "Wildtype" and not annotation and accession_linked
                       and general.get("experiment_type") == "InVitro")
    assay = {
        "snapshot": "SABIO-RK 2026-09-20", "source_line": row["jsonl_line"],
        "substrate": substrate, "substrate_match": substrate is not None,
        "reaction_match": identity == "directed_reaction_supported", "reaction_identity": identity,
        "equation": row["reaction"]["equation"],
        "source_rhea_ids": [x["value"] for x in row["reaction_xrefs"] if x["key"].lower().startswith("rhea")],
        "attribution": "accession_linked_assay" if accession_linked else row["attribution"],
        "source_assay_attribution": row["attribution"], "assay_proteins": description.get("proteins"),
        "temperature_c": temperature, "ph": _point(conditions.get("envvar_ph")),
        "conditions": conditions, "construct": annotation or wildtype or "unspecified",
        "recombinant": description.get("is_recombinant"), "expression_host": description.get("expressed_in"),
        "organism": (general.get("organism") or {}).get("name"), "strain": (general.get("strain") or {}).get("name"),
        "assay_comment": general.get("comment"),
        "modifiers": [{"role": x["role"], "compound": (x.get("compound") or {}).get("name")}
                      for x in row["reaction"]["species"] if x["role"] not in {"Substrate", "Product", "Catalyst"}],
        **_citations([row["publication"]]),
    }
    for index, param in enumerate(row["kineticlaw"]["parameter"]):
        kind = _name((param.get("parameter_type") or {}).get("name"))
        if kind not in SABIO_PARAMETERS:
            continue
        value = _point(param)
        unit = (param.get("unit") or {}).get("name")
        rate = kind in RATE_KINDS and value is not None and value > 0 and unit not in (None, "", "-")
        annotations = " ".join(str(s) for s in (general.get("comment"), conditions.get("comment"), param.get("comment")) if s)
        heat_treatment = bool(HEAT_TREATMENT.search(annotations))
        measured = bool(rate and not heat_treatment and temperature is not None and
                        identity in {"directed_reaction_supported", "substrate_hydrolysis_only"})
        yield {**assay, "measurement_kind": kind, "value": value, "unit": unit,
               "parameter": param, "parameter_index": index, "heat_treatment_mentioned": heat_treatment,
               "measured_catalytic_rate": measured,
               "activity_at_assay_temperature": measured and wildtype_single and substrate in REACTIONS[rhea_id][0]}


def _brenda(row, rhea_id):
    original = row["original"]
    raw_value = original["value"]
    measurement = BRENDA_VALUE.fullmatch(str(raw_value).strip())
    value = float(measurement[1]) if measurement else None
    substrate = _name(measurement[2]) if measurement else ""
    # Retain the substrate even when the value is a range, inequality, or qualitative field.
    if not substrate:
        field = re.search(r"\{([^{}]+)\}\s*$", str(raw_value))
        substrate = _name(field[1]) if field else None
    exact, generic, _ = REACTIONS[rhea_id]
    match = substrate in exact | generic
    comment = original.get("comment") or ""
    condition = CONDITIONS.search(comment)
    ph, temperature = map(float, condition.groups()) if condition else (None, None)
    # The distributed BRENDA export omits units and these rows carry no experimental sequence.
    # Topt, Km, a co-cited paper or an activity of unspecified substrate cannot fill those gaps.
    yield {
        "snapshot": "BRENDA 2026.1", "measurement_kind": row["parameter_field"],
        "value": value, "unit": None, "source_value": raw_value, "substrate": substrate,
        "substrate_match": match, "reaction_match": False,
        "reaction_identity": "substrate_only" if match else ("substrate_mismatch" if substrate else "unspecified"),
        "temperature_c": temperature, "ph": ph, "comment": comment,
        "construct": "see source protein records and assay commentary", "protein_records": row["protein_records"],
        "measured_catalytic_rate": False, "activity_at_assay_temperature": False,
        **_citations(list(row["publications"].values())),
    }


def search(path, rhea_id, candidates):
    """Return accession-linked assay parameters, including uninformative and conflicting observations."""
    if rhea_id not in REACTIONS:
        raise ValueError("Unsupported directed food-sugar Rhea ID")
    results = {accession: [] for accession in candidates}
    if not results:
        return results
    # The DB's primary key indexes EC rather than accession. Parse only the candidate-linked rows.
    sql = """SELECT a.body FROM assays AS a WHERE EXISTS (
                 SELECT 1 FROM json_each(a.body,'$.accessions') AS member
                 JOIN json_each(?) AS requested ON requested.value=member.value)
             ORDER BY a.ec,a.source,a.entry_id"""
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for body, in db.execute(sql, (json.dumps(list(results)),)):
            row = json.loads(body)
            observations = list(_sabio(row, rhea_id) if row["source"] == "SABIO-RK" else _brenda(row, rhea_id))
            for accession in row["accessions"]:
                if accession in results:
                    results[accession].extend({
                        "source": row["source"], "source_record_id": str(row["entry_id"]), "ec": row["ec"],
                        "accession": accession, "source_accessions": row["accessions"], "attribution": row["attribution"],
                        "sequence_verified": False, "sequence_sha256": None,
                        "sequence_basis": "The assay archive supplies accession links without the assayed protein sequence.",
                        **observation,
                    } for observation in observations)
    return results
