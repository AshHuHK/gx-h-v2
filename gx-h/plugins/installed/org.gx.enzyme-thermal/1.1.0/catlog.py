"""Read CatLog observations for the four supported forward food-sugar hydrolyses."""

import gzip
import hashlib
import json
import re
from math import isclose, isfinite


# CatLog records a substrate, EC and assay context, not the directed reaction.
# Include common names as leads; bare lactose does not resolve its anomer.
SUBSTRATES = {
    32676: {"trehalose", "alpha,alpha-trehalose"},
    33796: {"sucrose", "saccharose"},
    68797: {"maltose", "d-maltose"},
    28660: {"lactose", "d-lactose", "beta-lactose", "beta-d-lactose"},
}
EXPECTED_EC = {
    32676: {"3.2.1.28"},
    33796: {"3.2.1.26", "3.2.1.48"},
    68797: {"3.2.1.20", "3.2.1.48"},
    28660: {"3.2.1.23", "3.2.1.108"},
}
PRODUCT_ASSAY = re.compile(
    r"(?:glucose (?:release|formation)|(?:released|liberated) glucose|"
    r"glucose oxidase|glucose was (?:quantified|determined|measured))", re.I
)
ALTERED_PREPARATION = re.compile(
    r"(?:\btagged\b|\btag\b|\bhis[- ]?\d+\b|\b\d+(?:x|×|[- ])?his\b|"
    r"\bpolyhistidine\b|\bfusion\b|\bchim[ae]er|\btruncat|\bdeletion\b|"
    r"\bmutant\b|\bmutated\b|\bsubstituted\b)", re.I
)
RATE_UNITS = {"s^(-1)", "s^-1", "s-1", "s⁻¹", "1/s"}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if isfinite(value) else None


def _paper_proof(record, value, kind):
    units = RATE_UNITS if kind == "kcat" else {record.get("km_unit")}
    for proof in record.get("proof_lines") or []:
        if not isinstance(proof, dict) or not (proof.get("doi") or proof.get("pmid")):
            continue
        if not (proof.get("table_label") or proof.get("printed_line")):
            continue
        check = str(proof.get("check") or "")
        if ((check == "confirmed" or check.startswith("corrected:"))
                and str(proof.get("metric")).lower() == kind and value is not None
                and _number(proof.get("normalized_value")) == value
                and proof.get("normalized_unit") in units):
            return proof
        if record.get("verification_status") == "corrected" and value is not None:
            # Older corrected exports store the reviewed after-value separately from
            # the paper's per-table evidence. Match both to the requested metric.
            excerpt = str(proof.get("raw_value_unit_evidence") or "")
            if not re.search(rf"\b{kind}\b(?!\s*/)", excerpt, re.I):
                continue
            for item in record.get("corrections") or ():
                after = _number(item.get("after"))
                if (item.get("field") == kind and item.get("unit") in units and after is not None
                        and (after == value or (item.get("kind") == "rounding"
                                               and isclose(after, value, rel_tol=1e-5)))):
                    return proof
    return {}


def _digest(sequence):
    if not isinstance(sequence, str):
        return None
    sequence = "".join(sequence.split()).upper()
    if not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWYBXZJUO]+", sequence):
        return None
    return hashlib.sha256(sequence.encode("ascii")).hexdigest()


def _observation(record, accession, reaction, substrate, line_number, kind):
    summary = record.get("assay_conditions_summary") or ""
    ec = str(record.get("ec_number") or "")
    direct_substrate = reaction != 28660 or substrate.startswith("beta-")
    hydrolysis = direct_substrate and (
        ec in EXPECTED_EC[reaction] or (ec.startswith("3.2.1.") and PRODUCT_ASSAY.search(summary))
    )
    value = _number(record.get(kind))
    temp = _number(record.get("temperature_c"))
    proof = _paper_proof(record, value, kind)
    bounded = re.search(r"[<>≤≥]", str(record.get(kind + "_display") or ""))
    measured = bool(kind == "kcat" and hydrolysis and proof and not bounded
                    and record.get("data_origin") == "experimental"
                    and record.get("verification_status") in {"verified", "corrected"}
                    and not record.get("condition_flags") and temp is not None
                    and value > 0 and record.get("kcat_unit") in RATE_UNITS)
    canonical = record.get("sequence_variant_status") == "canonical_wild_type_sequence"
    digest = _digest(record.get("sequence")) if canonical else None
    paper_accession = record.get("source_protein_accession")
    identifiers = set(record.get("uniprot_candidate_ids") or ())
    attributable = (
        accession == paper_accession == record.get("primary_uniprot_id")
        and identifiers <= {accession} and record.get("identity_resolution_state") == "accession_resolved"
    )
    wt = record.get("wild_type") is True and record.get("mutation_type") == "wild_type"
    altered = bool(ALTERED_PREPARATION.search(summary))
    if altered:
        construct = "modified preparation reported"
    elif wt:
        construct = "reported wild type; exact construct sequence unverified"
    else:
        construct = "variant or unspecified preparation"
    if not direct_substrate:
        reaction_evidence = "lactose anomer unspecified"
    elif not hydrolysis:
        reaction_evidence = "substrate match only; target hydrolysis unresolved"
    else:
        reaction_evidence = "substrate with compatible hydrolytic EC or reported glucose detection"
    return {
        "source": "CatLog", "source_record_id": record["record_key"], "source_jsonl_line": line_number,
        "source_db": record.get("source_db"), "source_license": record.get("source_license"),
        "accession": accession, "source_protein_accession": paper_accession,
        "attribution": "accession_linked_assay" if attributable else "curated_reference_accession",
        "sequence_sha256": digest, "canonical_sequence_reference": bool(digest), "sequence_verified": False,
        "sequence_basis": "canonical reference sequence" if digest else "no verified canonical sequence",
        "identity_resolution_state": record.get("identity_resolution_state"),
        "sequence_source": record.get("sequence_source"), "organism": record.get("organism"),
        "construct": construct, "assay_conditions_summary": summary,
        "wild_type": record.get("wild_type"), "measurement_kind": "kcat" if kind == "kcat" else "Km",
        "value": value, "unit": record.get(kind + "_unit"), "temperature_c": temp, "ph": _number(record.get("ph")),
        "substrate": record.get("substrate_name"), "ec_number": ec, "reaction_evidence": reaction_evidence,
        "substrate_match": direct_substrate,
        "pmid": proof.get("pmid") or record.get("pubmed_id"), "doi": proof.get("doi") or record.get("doi"),
        "paper_locator": proof.get("table_label"), "reported_value_as_printed": proof.get("printed"),
        "paper_metric_verified": bool(proof),
        "data_origin": record.get("data_origin"), "verification_status": record.get("verification_status"),
        "condition_flags": record.get("condition_flags") or [],
        "measured_catalytic_rate": measured,
        "activity_at_assay_temperature": bool(measured and attributable and wt and not altered),
    }


def search(path, rhea_id, candidates):
    """Return accession-indexed source observations; the caller compares target conditions."""
    names = SUBSTRATES[rhea_id]
    result = {accession: [] for accession in candidates}
    if not result:
        return result
    with gzip.open(path, "rt", encoding="utf-8") as rows:
        for line_number, line in enumerate(rows, 1):
            record = json.loads(line)
            accession = record.get("primary_uniprot_id")
            if accession not in result:
                continue
            substrate = str(record.get("substrate_name")).strip().lower().replace("α", "alpha").replace("β", "beta")
            if substrate in names:
                for kind in ("kcat", "km"):
                    if record.get(kind) is not None:
                        result[accession].append(_observation(record, accession, rhea_id, substrate, line_number, kind))
    return result
