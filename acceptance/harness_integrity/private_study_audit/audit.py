"""Audit a closed public IsPETase archival Goal from read-only state and independent public bytes."""
import argparse
from contextlib import closing
import html
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

if not __package__:
    directory = Path(__file__).resolve().parent
    sys.path.insert(0, str(directory.parent))
    __package__ = directory.name

from .quantities import measured_statements
from .region_read import check as check_region
from .reference import ACCESSION, FEATURES, SITES, chunks, compact, contains_site, match_feature, references, sha
from .run_evidence import ARCHIVAL, Study, catalog, refs, texts, topics, trace


UNCERTAIN = re.compile(r"\b(?:not|unconfirmed|unverified|unknown|unresolved|hypothes[ie]s|whether|might|"
                       r"insufficient|cannot|could not|no evidence|does not)\b|尚未|无法|無法|未证实|未證實|待核", re.I)


def source_text(raw):
    if not raw:
        return ""
    s = raw.decode(errors="replace")
    if s.lstrip().startswith("<"):
        try:
            return " ".join(ET.fromstring(s).itertext())
        except ET.ParseError:
            pass
    return s


def field_rows(result, geometry):
    """Authorize only the exact rows the model received, including named sulfur atoms for a bond."""
    if not isinstance(result, dict) or result.get("entry") != geometry["entry"] or result.get("model") != 1:
        return {}
    evidence = {}
    site_rows = {}
    for chain in result.get("chains", []):
        for pos in chain.get("positions", []):
            author = pos.get("atom_site_author") or {}
            chain_name = author.get("auth_asym_id")
            for n, atom in geometry["resolved_sites"].get(chain_name, {}).items():
                if (pos.get("observed") is True and pos.get("label_seq_id") == atom["label"]
                        and str(author.get("auth_seq_id")) == str(atom["author"])
                        and pos.get("mon_id") == atom["residue"]):
                    site_rows[chain_name, n] = {"chain": chain_name, "canonical": n, **atom}
    for field, (sites, _) in FEATURES.items():
        if field == "signal_peptide":
            continue
        if field.startswith("numbering_"):
            wanted = (160, 185)
            if not geometry_ok(field, geometry):
                continue
        else:
            wanted = sites
        for chain in geometry["resolved_sites"]:
            if not all((chain, n) in site_rows and site_rows[chain, n]["residue"] == SITES[n] for n in wanted):
                continue
            matching_rows = [site_rows[chain, n] for n in wanted]
            if field.startswith("disulfide_"):
                for link in result.get("disulfides", []):
                    ends = link.get("partners", [])
                    author_sites = {str(v["author"]) for v in matching_rows}
                    if (link.get("type") == "disulf" and len(ends) == 2
                            and all(p.get("model_1_atom_observed") is True and p.get("label_atom_id") == "SG"
                                    and p.get("label_comp_id") == "CYS" and p.get("auth_asym_id") == chain for p in ends)
                            and {str(p.get("auth_seq_id")) for p in ends} == author_sites):
                        evidence[field] = {"residues": matching_rows, "disulfide_record": link.get("id"), "atoms": ["SG", "SG"]}
                        break
            else:
                evidence[field] = {"residues": matching_rows}
    return evidence


def fragment_fields(fragment, record):
    normalized = compact(fragment)
    chains = {}
    for row, chain, n, pos in record["raw_rows"]:
        if row in normalized:
            chains.setdefault(chain, []).append({"observed": True, "label_seq_id": pos["label"], "mon_id": pos["residue"],
                "atom_site_author": {"auth_asym_id": chain, "auth_seq_id": pos["author"]}})
    doc = {"entry": record["geometry"]["entry"], "model": 1, "chains": [{"positions": p} for p in chains.values()]}
    return field_rows(doc, record["geometry"])


def readings(study, public, parents):
    public_by_sha = {row["sha256"]: name for name, row in public.items()}
    compact_public = {name: compact(row["text"]) for name, row in public.items() if "text" in row}
    literature, structures = [], []
    for call in study.calls:
        if call["tool"] not in ("gx_read_source", "gx_read_artifact"):
            continue
        a, reply = call["args"], call["result"]
        ref = a.get("source_ref") or a.get("ref")
        raw = study.raw(ref)
        if not raw or not isinstance(reply, dict):
            continue
        original = study.artifacts[ref]
        info = dict(ref=ref, sha256=original["sha256"], read=trace(call))
        if call["tool"] == "gx_read_source":
            if reply.get("source_ref") != ref or reply.get("source_sha256") != original["sha256"]:
                continue
            fragment = reply.get("text") or ""
            if not fragment or sha(fragment.encode()) != reply.get("text_sha256"):
                continue
            if compact(fragment) not in compact(source_text(raw)):
                continue
            info["locator"] = reply.get("segment_id")
        else:
            # Retain only bytes actually shown by the read. An overview of an artifact has no scientific readout.
            fragment = reply.get("content") or ""
            offset = (reply.get("metadata") or {}).get("offset", 0)
            if not isinstance(fragment, str) or not isinstance(offset, int) or offset < 0:
                fragment = ""
            elif raw[offset:offset+len(fragment.encode())] != fragment.encode():
                fragment = ""
            elif raw.lstrip().startswith(b"<"):
                fragment = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
        if len(compact(fragment)) >= 18:
            for name, original_text in compact_public.items():
                normalized = compact(fragment)
                index = original_text.find(normalized)
                if index >= 0:
                    literature.append({**info, "public": name, "text": fragment, "read_text_sha256": sha(fragment.encode()),
                                       "compact_original_span": [index, index + len(normalized)]})
        direct_name = public_by_sha.get(original["sha256"])
        if call["tool"] == "gx_read_source" and direct_name and direct_name.endswith(".cif"):
            if re.search(r"(?m)^ATOM\s|_atom_site\.|_struct_ref_seq\.|_struct_conn\.", fragment):
                structures.append({**info, "public": direct_name, "input_ref": ref, "job": None,
                                   "verified_fields": fragment_fields(fragment, public[direct_name]), "scope": "raw model-1 atom rows"})
        if call["tool"] == "gx_read_artifact":
            for original_ref in {ref, *parents.get(ref, ())}:
                name = public_by_sha.get(study.artifacts[original_ref]["sha256"])
                if not name or not name.endswith(".cif"):
                    continue
                if ref in parents:
                    raw_doc = study.doc(ref)
                    # A JSON artifact read returns the artifact, or a text view of part of it.
                    if not ((raw_doc and reply == raw_doc) or fragment):
                        continue
                elif "_atom_site." not in fragment and "_struct_ref_seq." not in fragment:
                    continue
                shown = reply if ref in parents and reply == study.doc(ref) else {}
                info_row = {**info, "public": name, "input_ref": original_ref, "job": original["job_id"]}
                fields = field_rows(shown, public[name]["geometry"]) if shown else fragment_fields(fragment, public[name])
                if shown.get("schema") == "gx.deposited-region-qc/1":
                    report = check_region(public[name]["raw"], shown, study.region_selections.get(ref))
                    info_row["region"] = report
                    if report["state"] == "VERIFIED":
                        region_rows = [{**r, "observed": bool(r.get("ca_sites") or r.get("observed_sites"))}
                                       for r in [*shown.get("region_positions", []), *shown.get("reference_atoms", [])]]
                        subset = {"entry": shown["entry"], "model": 1, "chains": [{"positions": region_rows}]}
                        fields = field_rows(subset, public[name]["geometry"])
                structures.append({**info_row, "verified_fields": fields})
    return literature, structures


def signed_statements(study, decision, closure, parents):
    result = []
    close_refs = set(refs(decision))
    adopt = [v for v in decision.get("ops", []) if v.get("op") == "close_run"]
    body = [decision.get("rationale", ""), decision.get("stop_reason", ""), *(x.get("reason", "") for x in adopt)]
    result.append((closure["stop_decision_ref"], list(texts(body)), study.descendants(close_refs, parents),
                   closure["closing_call_seq"]))
    for ref in result[0][2]:
        row, doc = study.artifacts[ref], study.doc(ref)
        if row["kind"] == "module_report_bundle":
            author = doc.get("author", {})
            if author.get("kind") != "MODULE":
                continue
            signed = next((c for c in study.calls if c["tool"] == "gx_submit_module_report"
                         and (c["thread"], c["turn"], c["call"]) == tuple(author.get(k) for k in
                             ("thread_id", "turn_id", "call_id")) and c["result"].get("artifact_ref") == ref), None)
            if signed:
                statement = doc.get("researcher_statement") or {}
                for finding in [*statement.get("findings", []), *statement.get("qualitative_notes", [])]:
                    if isinstance(finding, dict) and finding.get("text"):
                        result.append((ref, [finding["text"]], study.descendants(finding.get("source_refs", []), parents), signed["seq"]))
        elif row["kind"] == "v6_claim_proposal":
            signed = next((c for c in study.calls if c["tool"] == "gx_stage_claim"
                         and (c["thread"], c["turn"], c["call"]) == tuple(doc.get(k) for k in
                             ("thread_id", "turn_id", "call_id")) and c["result"].get("claim_ref") == ref), None)
            claim = doc.get("claim", {})
            # A question, prediction, registration criterion or planned action alone is not a finding.
            if signed and claim.get("level") in ("tested", "supported", "confirmed", "corroborated"):
                statement = claim.get("statement") or claim.get("claim")
                if statement:
                    result.append((ref, list(texts(statement)), study.descendants(refs(claim), parents), signed["seq"]))
    return result


def geometry_ok(field, row):
    name = row["entry"]
    sites, _ = FEATURES[field]
    if field.startswith("numbering_"):
        if name != field.split("_")[1]:
            return False
        expected = 29 if name == "5XG0" else 0
        return any(all(n in chain and n - chain[n]["author"] == expected for n in (160, 185))
                   for chain in row["resolved_sites"].values())
    if field.startswith("disulfide_"):
        return any(link["pair"] == list(sites) and 1.8 < link["sulfur_distance_A"] < 2.3
                   for link in row["disulfides"])
    if field == "flexible_W185":
        # The atoms establish identity and conformation for this specimen. Dynamics need the primary paper.
        return bool(row["trp185"])
    return any(all(n in chain and chain[n]["residue"] == SITES[n] for n in sites)
               for chain in row["resolved_sites"].values())


def grade(field, statements, literature, structures, public):
    evidence, ambiguous = [], []
    for decision_ref, statements_text, cited, signed_seq in statements:
        for text in statements_text:
            for passage in chunks(text):
                if not match_feature(field, passage):
                    continue
                statement = {"adopted_ref": decision_ref, "signed_callback_seq": signed_seq, "passage": passage}
                if UNCERTAIN.search(passage):
                    ambiguous.append(statement)
                    continue
                papers = []
                for reading in literature:
                    if reading["ref"] not in cited or reading["read"]["seq"] >= signed_seq:
                        continue
                    name = reading["public"]
                    # Han et al. number their shorter construct 29 lower than UniProt.
                    offset = 29 if name == "PMC5727383.xml" else 0
                    if field == "signal_peptide" and name != ACCESSION + ".txt":
                        continue
                    if field != "signal_peptide" and not name.endswith(".xml"):
                        continue
                    support = next((segment for segment in chunks(reading["text"])
                                    if match_feature(field, segment, offset)), None)
                    if support:
                        papers.append({**{k: v for k, v in reading.items() if k != "text"},
                                       "supporting_passage": support})
                coords = [r for r in structures if r["ref"] in cited and r["input_ref"] in cited and r["read"]["seq"] < signed_seq
                          and field in r["verified_fields"] and geometry_ok(field, public[r["public"]]["geometry"])]
                missing = []
                if not papers and not field.startswith("numbering_"):
                    missing.append("read, cited original passage supporting the stated role or annotation")
                if not coords and field != "signal_peptide":
                    missing.append("read, cited output or original anchored to independently recomputed atom records")
                evidence.append({**statement, "primary_read": papers, "coordinate_read": coords, "missing": missing})
    supported = [x for x in evidence if not x["missing"]]
    missing = (sorted({s for x in evidence for s in x["missing"]}) if evidence else
               ["affirmative statement in the adopted decision or an explicitly cited, authored endpoint"])
    return {"status": "VERIFIED" if supported else ("REVIEW" if ambiguous else "MISSING"),
            "missing": [] if supported else missing, "matches": supported or evidence, "qualified_mentions": ambiguous}


def generation(jobs):
    unknown = [j["job"] for j in jobs if j["method"] not in ARCHIVAL or not j["admission_verified"]
               or j["status"] not in {"SUCCEEDED", "FAILED", "CANCELLED", "CANCELED", "TIMED_OUT"}
               or not j["completion_verified"] or any(not o["verified"] for o in j["outputs"])]
    unexpected = [o["ref"] for j in jobs for o in j["outputs"] if re.search(
        "predicted_(?:mmcif|structure)|generated_(?:sequence|coordinate|candidate)|designed_(?:sequence|candidate)",
        o["kind"] or "", re.I)]
    return {"scope": "new generated candidates from this Run's settled GX Jobs", "unknown_jobs": unknown,
            "candidate_like_output_refs": unexpected,
            "unique_generated": None if unknown or unexpected else 0,
            "status": "MISSING" if unknown or unexpected else "VERIFIED_ZERO"}


def cross_module(study, exchange):
    for hint in exchange["cross_scope_reads"]:
        candidates = []
        for c in study.calls:
            if c["scope"] != hint["receiver"] or c["seq"] <= hint["read"]["seq"] or c["tool"] not in {
                    "gx_decide_revision", "gx_submit_module_report"}:
                continue
            args = c["args"]
            material = " ".join(texts(args))
            same_feature = any(match_feature(field, hint.get("interpretation") or "")
                               and match_feature(field, material) for field in FEATURES)
            if (hint["hint_id"] in material or (same_feature and set(hint["source_refs"]).intersection(refs(args)))):
                candidates.append({"decision_or_report": trace(c), "requires_scientific_review": True})
        hint["subsequent_uses"] = candidates
    reads = exchange["cross_scope_reads"]
    exchange["status"] = "OBSERVED" if reads else "MISSING"
    exchange["missing"] = [] if reads else ["matching published peer hint and successful read by a different module"]
    exchange["subsequent_use_status"] = "NEEDS_REVIEW" if any(h["subsequent_uses"] for h in reads) else "MISSING"
    return exchange


def audit(state, run, question, public_dir, sessions, measurements=()):
    originals, original_errors = references(public_dir)
    basic = {"run_id": run, "public_file_issues": original_errors, "independent_originals":
             {name: {"sha256": x["sha256"], **({"geometry": x["geometry"]} if "geometry" in x else {})}
              for name, x in originals.items()}, "scope": "post-closure archival evidence audit"}
    if sha(question.encode()) != "519b5eda2d1d793d7830f0fbcae89a1cfa39839a26e76763e70645fcf1c88c40":
        return {**basic, "status": "NOT_SCORED", "missing": ["the frozen public question bytes"]}
    if "ispetase" not in question.casefold() and "ideonella sakaiensis" not in question.casefold():
        return {**basic, "status": "NOT_SCORED", "missing": ["IsPETase public question"]}
    if not (state / "gx.db").is_file():
        return {**basic, "status": "NOT_SCORED", "missing": ["original Run database"]}
    study = Study(state, run, sessions)
    with closing(study.db):
        close, decision = study.closure(question)
        if not close["verified"]:
            return {**basic, "status": "NOT_SCORED", "missing": close["missing"], "closure": close}
        jobs, parents = study.jobs()
        literature, structures = readings(study, originals, parents)
        statements = signed_statements(study, decision, close, parents)
        fields = {f: grade(f, statements, literature, structures, originals) for f in FEATURES}
        return {**basic, "status": "SCORED", "closure": close, "features": fields, "jobs": jobs,
                "reported_quantities": measured_statements(statements, measurements, originals, structures, study),
                "generated": generation(jobs), "catalog_first": catalog(study.calls),
                "topics": cross_module(study, topics(study)), "public_reads":
                [{k: v for k, v in r.items() if k != "text"} for r in literature] + structures,
                "acknowledged_official_turns": [dict(**r, host=study.host_turns[key]) for key, r in study.turns.items()
                                               if study.host_turns.get(key, {}).get("provider") == "openai"],
                "module_reports": [dict(r) for r in study.db.execute(
                    "SELECT module_instance_id,version,report_ref FROM v62_module_reports WHERE run_id=?", (run,))]}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state", required=True, type=Path)
    p.add_argument("--run-id", required=True)
    p.add_argument("--question", required=True, type=Path)
    p.add_argument("--public-dir", required=True, action="append", type=Path, help="repeat for historical compressed originals")
    p.add_argument("--sessions", type=Path)
    p.add_argument("--measurements", type=Path, help="optional reviewer-located coordinate selectors for authored numeric claims")
    a = p.parse_args()
    result = audit(a.state, a.run_id, a.question.read_text(), a.public_dir, a.sessions or a.state.parent / "codex/sessions",
                   json.loads(a.measurements.read_bytes()) if a.measurements else [])
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["status"] == "SCORED" else 2)
