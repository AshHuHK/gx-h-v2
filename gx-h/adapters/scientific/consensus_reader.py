"""Representation consumed by the signed orthogonal-consensus worker."""

def candidate_view(row, chain, parent, source_ref, ordinal):
    """Expose a producer assertion with its locator; a missing flag stays missing."""
    view = dict(row)
    raw = row["raw_measurements"] if isinstance(row.get("raw_measurements"), dict) else {}
    chem = row["chemical_identity"] if isinstance(row.get("chemical_identity"), dict) else {}
    verdicts = row["verdicts"] if isinstance(row.get("verdicts"), dict) else {}
    flag = raw.get("chemical_identity_confirmed_flag")
    if chem.get("confirmed") is None and not verdicts.get("chemical_identity_verdict") and flag in (0, 1):
        view["chemical_identity"] = {**chem, "confirmed": bool(flag), "basis": "producer_reported",
            "source_ref": source_ref, "pointer": f"/candidates/{ordinal}/raw_measurements/chemical_identity_confirmed_flag"}
    lineage = row["evaluation_lineage"] if isinstance(row.get("evaluation_lineage"), dict) else {}
    parent_sha = lineage.get("parent_cohort_sha256")
    parent_ref = lineage.get("parent_cohort_artifact_ref") or ""
    matches_parent = ((not parent_sha or parent_sha == parent.get("sha256"))
                      and (not str(parent_ref).startswith("gxa_") or parent_ref == parent.get("artifact_ref")))
    if chain and matches_parent and not (row.get("lineage_chain") or lineage.get("lineage_chain")):
        view["lineage_chain"] = chain
    return view
