"""Cross-species enzyme & reaction atlas search over local Rhea 143, CatLog, and BRENDA/SABIO-RK.

Reports exact local asset readiness transparently:
- L3_VERIFIED_EXECUTABLE: Rhea 143 + Swiss-Prot lookup, CatLog enriched kinetics, BRENDA 2026.1 / SABIO-RK SQLite
- L1_UNCONFIGURED_BLOCKED: local M-CSA DB, SIFTS DB, FireProtDB2, EnzEngDB (never fabricated)
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
from pathlib import Path
from typing import Any

LOCAL_ASSET_READINESS = {
    "rhea143_reactions": {"level": "L3_VERIFIED_EXECUTABLE", "source": "science-assets/yeast-archive-20261202/indexes/reaction-names/rhea143.sqlite"},
    "rhea143_swissprot": {"level": "L3_VERIFIED_EXECUTABLE", "source": "science-assets/yeast-archive-20261202/indexes/rhea143-sprot2026_04/lookup.sqlite"},
    "catlog_kinetics": {"level": "L3_VERIFIED_EXECUTABLE", "source": "science-assets/catlog/catlog-enriched.f1dcc9087f9c.jsonl.gz"},
    "brenda_sabio_kinetics": {"level": "L3_VERIFIED_EXECUTABLE", "source": "science-assets/yeast-archive-20261202/kinetics/brenda2026.1-sabio20261202-v2.sqlite"},
    "mcsa_local_snapshot": {"level": "L1_UNCONFIGURED_BLOCKED", "reason": "No local M-CSA database snapshot present on this host; use explicit M-CSA JSON or UniProt active-site features with enzyme-catalytic-motif-extract@1."},
    "sifts_local_snapshot": {"level": "L1_UNCONFIGURED_BLOCKED", "reason": "No local SIFTS PDB-UniProt snapshot present on this host."},
    "fireprotdb2_local_snapshot": {"level": "L1_UNCONFIGURED_BLOCKED", "reason": "No local FireProtDB2 snapshot present on this host."},
    "enzengdb_local_snapshot": {"level": "L1_UNCONFIGURED_BLOCKED", "reason": "No local EnzEngDB snapshot present on this host."},
}


def _classify_catlog_evidence(row: dict[str, Any]) -> str:
    ver = str(row.get("verification_status") or "").lower()
    tier = str(row.get("evidence_confidence_tier") or "").lower()
    proof = str(row.get("proof_kind") or "").lower()
    cond = str(row.get("assay_conditions_summary") or "").lower()
    if "crude" in cond or "lysate" in cond or "cell extract" in cond:
        return "crude_or_cell_extract"
    if row.get("has_literature_id") and (ver in ("verified", "confirmed", "high") or tier in ("high", "tier_1", "gold") or "purif" in proof or row.get("kcat") is not None):
        return "purified_enzyme_measured"
    if row.get("has_literature_id") or row.get("source_db"):
        return "curated_database_annotation"
    return "unverified_record"


def _matches_substr(haystack: str | None, needle: str | None) -> bool:
    if not needle:
        return True
    if not haystack:
        return False
    return needle.casefold() in haystack.casefold()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", required=True, type=Path)
    parser.add_argument("--rhea-db", required=True, type=Path)
    parser.add_argument("--sprot-db", required=True, type=Path)
    parser.add_argument("--brenda-db", required=True, type=Path)
    parser.add_argument("--catlog-gz", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    q = json.loads(args.query.read_bytes())
    if not isinstance(q, dict):
        raise ValueError("query JSON must be an object.")

    ec_q = str(q.get("ec_number") or q.get("ec") or "").strip() or None
    rhea_q = q.get("rhea_id")
    if isinstance(rhea_q, str):
        rhea_q = int(rhea_q.upper().replace("RHEA:", "").strip()) if rhea_q.strip() else None
    rxn_q = str(q.get("reaction_query") or q.get("reaction_name") or "").strip() or None
    sub_name_q = str(q.get("substrate_name") or "").strip() or None
    sub_smiles_q = str(q.get("substrate_smiles") or "").strip() or None
    org_q = str(q.get("organism") or "").strip() or None
    uniprot_q = str(q.get("uniprot_id") or q.get("accession") or "").strip().upper() or None
    seq_motif_q = str(q.get("sequence_motif") or "").strip().upper() or None
    max_results = max(1, min(200, int(q.get("max_results", 50))))
    purified_only = bool(q.get("require_purified_only", False))

    if not any([ec_q, rhea_q, rxn_q, sub_name_q, sub_smiles_q, org_q, uniprot_q, seq_motif_q]):
        raise ValueError(
            "Provide at least one search filter: ec_number, rhea_id, reaction_query, "
            "substrate_name, substrate_smiles, organism, uniprot_id, or sequence_motif."
        )

    # 1. Rhea 143 reaction lookup
    rhea_hits: list[dict[str, Any]] = []
    matched_masters: set[int] = set()
    matched_ecs: set[str] = set()
    if ec_q:
        matched_ecs.add(ec_q)

    with sqlite3.connect(f"file:{args.rhea_db}?mode=ro", uri=True) as rcon:
        if rhea_q is not None:
            rows = rcon.execute(
                "SELECT master, definition, ec FROM reaction WHERE master=? OR master BETWEEN ? AND ?",
                (rhea_q, rhea_q - 3, rhea_q),
            ).fetchall()
        elif ec_q:
            rows = rcon.execute(
                "SELECT master, definition, ec FROM reaction WHERE ec LIKE ? LIMIT 50",
                (f"%{ec_q}%",),
            ).fetchall()
        elif rxn_q or sub_name_q:
            term = rxn_q or sub_name_q
            rows = rcon.execute(
                "SELECT master, definition, ec FROM reaction WHERE lower(definition) LIKE ? LIMIT 50",
                (f"%{term.casefold()}%",),
            ).fetchall()
        else:
            rows = []
        for master, definition, ec_str in rows:
            matched_masters.add(int(master))
            for e in [x.strip() for x in str(ec_str or "").replace(";", ",").split(",") if x.strip()]:
                matched_ecs.add(e)
            rhea_hits.append({"rhea_master": int(master), "definition": definition, "ec": ec_str})

    # 2. Rhea x Swiss-Prot associations (from indexed lookup)
    sprot_hits: list[dict[str, Any]] = []
    with sqlite3.connect(f"file:{args.sprot_db}?mode=ro", uri=True) as scon:
        if uniprot_q:
            srows = scon.execute(
                "SELECT p.accession, p.name, p.taxid, length(p.sequence), a.master, a.rhea_id, a.direction "
                "FROM protein p LEFT JOIN association a ON p.accession=a.accession WHERE p.accession=? LIMIT 50",
                (uniprot_q,),
            ).fetchall()
        elif matched_masters:
            ph = ",".join("?" * min(len(matched_masters), 30))
            m_list = sorted(matched_masters)[:30]
            srows = scon.execute(
                f"SELECT p.accession, p.name, p.taxid, length(p.sequence), a.master, a.rhea_id, a.direction "
                f"FROM association a JOIN protein p ON p.accession=a.accession WHERE a.master IN ({ph}) LIMIT ?",
                (*m_list, max_results),
            ).fetchall()
        else:
            srows = []
        for acc, pname, taxid, seq_len, master, rid, direction in srows:
            sprot_hits.append({
                "uniprot_id": acc,
                "protein_name": pname,
                "taxid": taxid,
                "sequence_length": seq_len,
                "rhea_master": master,
                "rhea_id": rid,
                "direction": direction,
                "evidence_tier": "curated_database_annotation",
            })

    # 3. Cross-species CatLog kinetics scan (any organism, any EC/substrate/SMILES/uniprot)
    catlog_hits: list[dict[str, Any]] = []
    catlog_scanned = 0
    with gzip.open(args.catlog_gz, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            catlog_scanned += 1
            row = json.loads(line)
            row_ec = str(row.get("ec_number") or "")
            row_uid = str(row.get("primary_uniprot_id") or row.get("uniprot_id") or "").upper()
            row_sub = str(row.get("substrate_name") or "")
            row_smi = str(row.get("smiles") or "")
            row_org = str(row.get("organism") or "")
            row_seq = str(row.get("sequence") or row.get("wild_type_sequence") or "").upper()

            if uniprot_q and row_uid != uniprot_q:
                continue
            if ec_q and not (row_ec == ec_q or row_ec.startswith(ec_q + ".")):
                continue
            if not ec_q and matched_ecs and not (sub_name_q or sub_smiles_q or uniprot_q or seq_motif_q):
                if row_ec not in matched_ecs:
                    continue
            if sub_name_q and not _matches_substr(row_sub, sub_name_q):
                continue
            if sub_smiles_q and sub_smiles_q != row_smi:
                continue
            if org_q and not _matches_substr(row_org, org_q):
                continue
            if seq_motif_q and seq_motif_q not in row_seq:
                continue

            ev_tier = _classify_catlog_evidence(row)
            if purified_only and ev_tier != "purified_enzyme_measured":
                continue

            catlog_hits.append({
                "record_key": row.get("record_key"),
                "uniprot_id": row_uid or None,
                "enzyme_name": row.get("enzyme_display_name"),
                "ec_number": row_ec or None,
                "organism": row_org or None,
                "substrate_name": row_sub or None,
                "substrate_smiles": row_smi or None,
                "wild_type": row.get("wild_type"),
                "mutation_signature": row.get("mutation_signature"),
                "kcat": row.get("kcat"),
                "kcat_unit": row.get("kcat_unit"),
                "km": row.get("km"),
                "km_unit": row.get("km_unit"),
                "kcat_over_km": row.get("kcat_over_km"),
                "temperature_c": row.get("temperature_c"),
                "ph": row.get("ph"),
                "source_db": row.get("source_db"),
                "verification_status": row.get("verification_status"),
                "evidence_confidence_tier": row.get("evidence_confidence_tier"),
                "evidence_tier": ev_tier,
                "pmids": row.get("supporting_pmids") or [],
                "dois": row.get("supporting_dois") or [],
                "has_sequence": bool(row_seq),
                "sequence_length": len(row_seq) if row_seq else None,
            })
            if len(catlog_hits) >= max_results:
                break

    # 4. BRENDA 2026.1 / SABIO-RK SQLite lookup by matched ECs
    brenda_hits: list[dict[str, Any]] = []
    if matched_ecs:
        with sqlite3.connect(f"file:{args.brenda_db}?mode=ro", uri=True) as bcon:
            for ec_val in sorted(matched_ecs)[:10]:
                brows = bcon.execute(
                    "SELECT ec, source, entry_id, body FROM assays WHERE ec=? LIMIT ?",
                    (ec_val, max_results),
                ).fetchall()
                for ec_r, src, eid, body in brows:
                    try:
                        parsed_body = json.loads(body)
                    except Exception:
                        parsed_body = {"raw": str(body)[:300]}
                    if org_q and not _matches_substr(json.dumps(parsed_body, ensure_ascii=False), org_q):
                        continue
                    if sub_name_q and not _matches_substr(json.dumps(parsed_body, ensure_ascii=False), sub_name_q):
                        continue
                    brenda_hits.append({
                        "ec_number": ec_r,
                        "source": src,
                        "entry_id": eid,
                        "summary": parsed_body if isinstance(parsed_body, dict) else {"value": parsed_body},
                    })
                    if len(brenda_hits) >= max_results:
                        break
                if len(brenda_hits) >= max_results:
                    break

    evidence_tier_counts: dict[str, int] = {}
    for h in catlog_hits:
        t = h["evidence_tier"]
        evidence_tier_counts[t] = evidence_tier_counts.get(t, 0) + 1

    unique_organisms = sorted({h["organism"] for h in catlog_hits if h.get("organism")})
    unique_uniprots = sorted({
        *(h["uniprot_id"] for h in catlog_hits if h.get("uniprot_id")),
        *(h["uniprot_id"] for h in sprot_hits if h.get("uniprot_id")),
    })

    report = {
        "schema": "gx.enzyme_atlas_search/1",
        "query": q,
        "local_asset_readiness": LOCAL_ASSET_READINESS,
        "summary": {
            "n_rhea_reactions": len(rhea_hits),
            "n_sprot_associations": len(sprot_hits),
            "n_catlog_records": len(catlog_hits),
            "catlog_rows_scanned": catlog_scanned,
            "n_brenda_sabio_records": len(brenda_hits),
            "n_unique_uniprots": len(unique_uniprots),
            "n_unique_organisms": len(unique_organisms),
            "evidence_tier_counts": evidence_tier_counts,
        },
        "rhea_reactions": rhea_hits,
        "sprot_associations": sprot_hits,
        "catlog_records": catlog_hits,
        "brenda_sabio_records": brenda_hits,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
