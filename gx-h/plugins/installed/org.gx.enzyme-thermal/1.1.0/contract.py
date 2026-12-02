"""Read natural enzyme candidates and the requested assay conditions."""
import math
import re


METHOD = "enzyme-thermal-evidence@2"
FORWARD_RHEA = (32676, 33796, 68797, 28660)
ACCESSION = re.compile(r"(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})")
SHA256 = re.compile(r"[0-9a-f]{64}")


def _identities(rows, *, ranked):
    if not isinstance(rows, list):
        raise ValueError("Provide a JSON list of candidate records.")
    result = []
    seen = set()
    for rank, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"Candidate {rank} must be a record.")
        accession = row.get("accession")
        digest = row.get("sequence_sha256")
        if not isinstance(accession, str) or not ACCESSION.fullmatch(accession):
            raise ValueError(f"Candidate {rank} needs a primary UniProt accession.")
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError(f"Candidate {accession} needs a full sequence SHA-256.")
        if accession in seen:
            raise ValueError(f"Duplicate candidate accession {accession}.")
        if ranked and (type(row.get("rank")) is not int or row["rank"] != rank):
            raise ValueError("The ranking must carry consecutive ranks in model order.")
        seen.add(accession)
        result.append({"accession": accession, "sequence_sha256": digest})
    return result


def _model_selection(doc, schema):
    ranking = _identities(doc.get("ranking"), ranked=True)
    top_k, n_scored = doc.get("top_k"), doc.get("n_scored")
    if type(top_k) is not int or top_k < 1 or type(n_scored) is not int or n_scored < 0:
        raise ValueError("The upstream report needs a positive top_k and a nonnegative n_scored.")
    if schema == "gx.enzyme_horizyn/1":
        if top_k > n_scored or len(ranking) != top_k:
            raise ValueError("Horizyn author report must supply each requested top hit.")
        return ranking
    if len(ranking) != n_scored:
        raise ValueError("Scored count disagrees with the model ranking.")
    selected = ranking[:top_k]
    if doc.get("top") != [row["accession"] for row in selected]:
        raise ValueError("The model's top accession list disagrees with its ranked rows.")
    return selected


def parse_candidates(doc):
    if not isinstance(doc, dict):
        raise ValueError("Supply an enzyme ranking report or a gx.enzyme_candidates/1 panel.")
    schema = doc.get("schema")
    if schema == "gx.enzyme_candidates/1":
        if set(doc) != {"schema", "rhea_id", "candidates"}:
            raise ValueError("A candidate panel requires schema, rhea_id and candidates.")
        rhea_id = doc["rhea_id"]
        candidates = _identities(doc["candidates"], ranked=False)
        if not candidates:
            raise ValueError("Supply at least one candidate in an explicit panel.")
    elif schema in ("gx.enzyme_ezhit/1", "gx.enzyme_horizyn/1", "gx.enzyme_horizyn_selected/1"):
        reaction = doc.get("reaction")
        if not isinstance(reaction, dict):
            raise ValueError("The model report must identify the directed reaction.")
        if schema == "gx.enzyme_ezhit/1":
            rhea_id = reaction.get("rhea_id") if reaction.get("rhea_id") is not None else reaction.get("lr")
            query = doc.get("query")
            if not isinstance(query, dict) or query.get("rhea_id") != rhea_id or reaction.get("direction") != "LR":
                raise ValueError("EzHit reaction and submitted forward query disagree.")
        else:
            rhea_id = doc.get("query_rhea_id")
            if reaction.get("lr") != rhea_id or doc.get("direction") != "LR":
                raise ValueError("Horizyn reaction and submitted forward query disagree.")
        candidates = _model_selection(doc, schema)
    else:
        raise ValueError("Supply the model's report.json or a gx.enzyme_candidates/1 panel.")
    if type(rhea_id) is not int or rhea_id not in FORWARD_RHEA:
        raise ValueError(f"Choose a supported forward sugar hydrolysis Rhea ID from {FORWARD_RHEA}.")
    return rhea_id, candidates


def parse_conditions(doc):
    if (not isinstance(doc, dict) or "target_temperature_c" not in doc
            or set(doc) - {"target_temperature_c", "ph", "hold_minutes"}):
        raise ValueError("Supply target_temperature_c, optional ph and optional hold_minutes.")
    for key, value in doc.items():
        if type(value) not in (int, float):
            raise ValueError(f"{key} must be a finite number.")
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(f"{key} must be a finite number.")
    if "ph" in doc and not 0 <= doc["ph"] <= 14:
        raise ValueError("Supply an assay pH from 0 to 14.")
    if "hold_minutes" in doc and doc["hold_minutes"] <= 0:
        raise ValueError("Supply a positive holding duration in minutes.")
    return dict(doc)
