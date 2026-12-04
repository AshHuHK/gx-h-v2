"""Check the two supported Horizyn protein pools and their directed food reactions."""

FOOD_REACTIONS = {32676, 33796, 68797}
SELECTED_REACTIONS = FOOD_REACTIONS | {28660}
AUTHOR_SIZE = 216132


def normalize(query, pool):
    if not isinstance(query, dict):
        raise ValueError("Supply one JSON object with rhea_id and optional source_pool, top_k.")
    document = dict(query)
    if document.pop("source_pool", pool) != pool:
        raise ValueError(f"This method uses source_pool={pool}.")
    allowed = {"rhea_id", "top_k"}
    maximum = AUTHOR_SIZE
    reactions = FOOD_REACTIONS
    if pool == "s288c":
        reactions = SELECTED_REACTIONS
        allowed.add("accessions")
        members = document.get("accessions")
        if not isinstance(members, list) or not 1 <= len(members) <= 6:
            raise ValueError("Supply an ordered list of one to six natural S288C accessions.")
        if any(not isinstance(a, str) or not a.isascii() or not a.isalnum() or not a.isupper()
               for a in members) or len(set(members)) != len(members):
            raise ValueError("Supply distinct uppercase primary accessions.")
        maximum = len(members)
    if set(document) - allowed:
        raise ValueError(f"Unknown {pool} query fields: {sorted(set(document) - allowed)}")
    if type(document.get("rhea_id")) is not int or document["rhea_id"] not in reactions:
        raise ValueError(f"Select a supported forward Rhea 142 reaction ID: {sorted(reactions)}")
    top_k = document.get("top_k", min(maximum, 5) if pool == "horizyn_author" else maximum)
    if type(top_k) is not int or not 1 <= top_k <= maximum:
        raise ValueError(f"top_k must be an integer from 1 to {maximum}.")
    return document
