"""Inputs for scoring a subset of a pinned natural-protein sequence pool."""

METHOD = "enzyme-ezhit@2"
REACTIONS = (28660, 28661, 32676, 32677, 33796, 33797, 68797, 68798)
POOLS = {
    "s288c": ("swissprot-2026_04-tax559292",
              "f8f26526b8a71897502464d55e9e247da1c73436d69712c13e765ff450262f0b"),
    "horizyn_author": ("horizyn_author",
                       "9030b850b18485ea877217487bbf4c5e6875d10ca1494bb2c17ed37c8e9d54e8"),
}
MAX_BATCH = 32


def validate_query(doc):
    allowed = {"rhea_id", "source_pool", "accessions", "pool_slice", "top_k", "preserve_direction"}
    if not isinstance(doc, dict) or set(doc) - allowed:
        raise ValueError(f"Expected a JSON query with fields from {sorted(allowed)}")
    if type(doc.get("rhea_id")) is not int or doc["rhea_id"] not in REACTIONS:
        raise ValueError(f"Select a directed Rhea ID from {REACTIONS}")
    if doc.get("source_pool", "s288c") not in tuple(POOLS):
        raise ValueError(f"Select a source_pool from {tuple(POOLS)}")
    if type(doc.get("top_k", 20)) is not int or doc.get("top_k", 20) < 1:
        raise ValueError("top_k must be a positive integer")
    if type(doc.get("preserve_direction", True)) is not bool:
        raise ValueError("preserve_direction must be boolean")
    if ("accessions" in doc) == ("pool_slice" in doc):
        raise ValueError("Provide exactly one of accessions and pool_slice")
    if "accessions" in doc:
        ids = doc["accessions"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BATCH or
                any(not isinstance(x, str) or not x.isascii() or not x.isalnum() for x in ids) or
                len(set(ids)) != len(ids)):
            raise ValueError(f"Provide 1..{MAX_BATCH} distinct alphanumeric accessions")
    else:
        window = doc["pool_slice"]
        if (not isinstance(window, dict) or set(window) != {"offset", "limit"} or
                type(window["offset"]) is not int or window["offset"] < 0 or
                type(window["limit"]) is not int or not 1 <= window["limit"] <= MAX_BATCH):
            raise ValueError(f"pool_slice requires a nonnegative offset and a limit of 1..{MAX_BATCH}")
