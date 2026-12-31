"""Zero-boilerplate open-world scientific database lookup over Clash proxy (RCSB PDB, UniProt, PubChem, ChEMBL, NCBI GEO).

Pure stdlib Python (zero external deps, strictly routed via mandatory Clash HTTP proxy http://127.0.0.1:7890).
Outputs `records.csv`, `records.json`, and `summary.json` with ready-to-fetch handles (`pdb:...`, `uniprot:...`, SMILES, URLs).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.parse
import urllib.request

GX_METHOD_SPEC = {
    "id": "data-query@1",
    "tier": "general",
    "description": "Open-world public scientific database search (RCSB PDB, UniProt, PubChem, ChEMBL, NCBI GEO) over Clash proxy returning structured IDs, SMILES, metadata & fetch handles.",
    "inputs": [],
    "outputs": [
        {"name": "records.csv", "object_type": "table"},
        {"name": "records.json", "object_type": "gx.data_query/1"},
        {"name": "summary.json", "object_type": "gx.data_query_summary/1"},
    ],
    "parameter_defaults": {"source": "pdb", "query": "", "limit": 15},
    "resources": {"cpu_threads": 1, "memory_mib": 512, "wall_seconds": 120},
    "method_card": {
        "family": "public_archive_search",
        "mechanism": "multi_database_rest_query_via_clash",
        "applicable_domain": {"inputs": ["database", "pdb", "uniprot", "pubchem", "chembl", "geo", "smiles", "dataset"]},
    },
    "reusable": False,
}

CLASH_PROXY = "http://127.0.0.1:7890"


class _ClashProxyEnforcer(urllib.request.BaseHandler):
    """Enforce mandatory Clash proxy for all non-loopback HTTP/HTTPS requests & redirects (ignores NO_PROXY/env)."""

    handler_order = 550

    def __init__(self, proxy_url: str = CLASH_PROXY) -> None:
        parsed = urllib.parse.urlsplit(proxy_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"refusing non-local proxy: {proxy_url!r}")
        self._proxy_addr = parsed.netloc

    def _apply(self, req: urllib.request.Request) -> urllib.request.Request:
        parsed = urllib.parse.urlsplit(req.full_url)
        if (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            req.add_unredirected_header("Host", parsed.netloc)
            req.set_proxy(self._proxy_addr, parsed.scheme)
        return req

    http_request = _apply
    https_request = _apply


def _http_req(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None, timeout: float = 20.0) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ClashProxyEnforcer(CLASH_PROXY))
    hdrs = {"User-Agent": "GX-v3.5-DataQuery/1.0", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _query_pdb(query: str, limit: int) -> list[dict[str, Any]]:
    body = json.dumps({
        "query": {"type": "terminal", "service": "full_text", "parameters": {"value": query}},
        "return_type": "entry",
        "request_options": {"paginate": {"start": 0, "rows": limit}},
    }).encode("utf-8")
    doc = json.loads(_http_req("https://search.rcsb.org/rcsbsearch/v2/query", data=body, headers={"Content-Type": "application/json"}).decode("utf-8"))
    out: list[dict[str, Any]] = []
    for r in doc.get("result_set") or ():
        pid = str(r.get("identifier") or "").strip().upper()
        if not pid:
            continue
        title, res = "", ""
        try:
            ed = json.loads(_http_req(f"https://data.rcsb.org/rest/v1/core/entry/{pid}", timeout=10.0).decode("utf-8"))
            title = str((ed.get("struct") or {}).get("title") or "")
            res_arr = (ed.get("rcsb_entry_info") or {}).get("resolution_combined") or []
            res = str(res_arr[0]) if res_arr else ""
        except Exception:
            pass
        out.append({"source": "pdb", "id": pid, "name": title, "extra": f"res={res}A" if res else "", "fetch_handle": f"pdb:{pid}.cif"})
    return out


def _query_uniprot(query: str, limit: int) -> list[dict[str, Any]]:
    url = "https://rest.uniprot.org/uniprotkb/search?" + urllib.parse.urlencode({"query": query, "format": "json", "size": str(limit)})
    doc = json.loads(_http_req(url).decode("utf-8"))
    out: list[dict[str, Any]] = []
    for r in doc.get("results") or ():
        acc = str(r.get("primaryAccession") or "")
        pname = ((r.get("proteinDescription") or {}).get("recommendedName") or {}).get("fullName", {}).get("value", "")
        org = (r.get("organism") or {}).get("scientificName", "")
        ln = (r.get("sequence") or {}).get("length", "")
        out.append({"source": "uniprot", "id": acc, "name": str(pname), "extra": f"org={org}; len={ln}", "fetch_handle": f"uniprot:{acc}"})
    return out


def _query_pubchem(query: str, limit: int) -> list[dict[str, Any]]:
    q_enc = urllib.parse.quote(query, safe="")
    url = f"https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{q_enc}/property/CanonicalSMILES,IsomericSMILES,MolecularWeight,IUPACName/JSON"
    doc = json.loads(_http_req(url).decode("utf-8"))
    out: list[dict[str, Any]] = []
    for p in (doc.get("PropertyTable") or {}).get("Properties") or ()[:limit]:
        cid = str(p.get("CID") or "")
        smi = str(p.get("CanonicalSMILES") or p.get("ConnectivitySMILES") or p.get("IsomericSMILES") or "")
        out.append({"source": "pubchem", "id": f"CID:{cid}", "name": str(p.get("IUPACName") or query), "extra": f"MW={p.get('MolecularWeight')}; SMILES={smi}", "fetch_handle": f"https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{cid}/SDF"})
    return out


def _query_chembl(query: str, limit: int) -> list[dict[str, Any]]:
    url = "https://www.ebi.ac.uk/chembl/api/data/molecule/search.json?" + urllib.parse.urlencode({"q": query, "limit": str(limit)})
    doc = json.loads(_http_req(url).decode("utf-8"))
    out: list[dict[str, Any]] = []
    for m in doc.get("molecules") or ():
        cid = str(m.get("molecule_chembl_id") or "")
        smi = str((m.get("molecule_structures") or {}).get("canonical_smiles") or "")
        out.append({"source": "chembl", "id": cid, "name": str(m.get("pref_name") or ""), "extra": f"SMILES={smi}", "fetch_handle": f"https://www.ebi.ac.uk/chembl/api/data/molecule/{cid}.json"})
    return out


def _query_geo(query: str, limit: int) -> list[dict[str, Any]]:
    s_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?" + urllib.parse.urlencode({"db": "gds", "term": query, "retmax": str(limit), "retmode": "json"})
    ids = (json.loads(_http_req(s_url).decode("utf-8")).get("esearchresult") or {}).get("idlist") or []
    if not ids:
        return []
    sum_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?" + urllib.parse.urlencode({"db": "gds", "id": ",".join(ids), "retmode": "json"})
    res = json.loads(_http_req(sum_url).decode("utf-8")).get("result") or {}
    out: list[dict[str, Any]] = []
    for gid in ids:
        it = res.get(str(gid))
        if not isinstance(it, dict):
            continue
        acc = str(it.get("accession") or gid)
        out.append({"source": "geo", "id": acc, "name": str(it.get("title") or ""), "extra": f"n_samples={it.get('n_samples')}; taxon={it.get('taxon')}", "fetch_handle": f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={acc}&targ=self&form=text&view=brief"})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", default="pdb", choices=("pdb", "uniprot", "pubchem", "chembl", "geo"))
    ap.add_argument("--query", required=True)
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    if not args.query.strip():
        raise ValueError("Provide a non-empty --query")
    args.out.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    fn = {"pdb": _query_pdb, "uniprot": _query_uniprot, "pubchem": _query_pubchem, "chembl": _query_chembl, "geo": _query_geo}[args.source]
    recs = fn(args.query.strip(), max(1, min(50, int(args.limit))))

    cols = ["source", "id", "name", "extra", "fetch_handle"]
    with (args.out / "records.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(recs)
    (args.out / "records.json").write_text(json.dumps({"schema": "gx.data_query/1", "source": args.source, "query": args.query, "records": recs}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = {
        "schema": "gx.data_query_summary/1", "method": "data-query@1", "source": args.source, "query": args.query,
        "gx_metrics": {"n_records": len(recs), "elapsed_s": round(time.monotonic() - t0, 2)},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
