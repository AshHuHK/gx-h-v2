"""Recover pinned catalogue publications in a disposable copy of a sealed research run."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from science_incident_archive import incident, verify_archive, verify_claims

from gx_core.p0 import enzyme_report_projection, research_report, v62_catalog, v62_sources, v621_policy
from gx_core.persistence import store


def replay(archive, output):
    archive = archive.resolve()
    output = output.resolve()
    if archive == output or archive in output.parents:
        raise ValueError("Use an output directory outside the sealed archive.")
    case = incident("enzyme")
    verify_archive(archive, case)
    run, close_seq = case["run_id"], case["close_cursor"]
    with TemporaryDirectory() as temp:
        state = Path(temp)
        with closing(sqlite3.connect(archive.joinpath("gx.db").as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(state / "gx.db")) as dst:
                src.backup(dst)
        for name in ("artifacts", "jobs", "runs", "threads"):
            if (archive / name).exists():
                shutil.copytree(archive / name, state / name)
        with closing(store.connect(state / "gx.db")) as db:
            version = v621_policy.pinned(db, run)
            old = v62_sources.EvidenceQuery(db, run, close_seq, version, "LEAD")
            candidates = list(db.execute("""SELECT artifact_ref FROM artifacts
                WHERE run_id=? AND kind IN (?,?) AND published=1 ORDER BY artifact_ref""",
                (run, v62_catalog.METHOD_SPEC, v62_catalog.SKILL_SPEC)))
            reports = [r[0] for r in db.execute("SELECT report_ref FROM v62_module_reports WHERE run_id=?", (run,))]
            before = {ref:old.source(ref).status for ref, in candidates}
            registered = {ref:event for ref, in candidates if before[ref]=="UNKNOWN"
                          and (event := v62_catalog.recover_card_publication(db, run, ref)) is not None}
            use = v62_sources.EvidenceQuery.current(db, run, "LEAD")
            supported = {ref:{"old":old.source(ref).status, "revised":use.source(ref).status}
                         for ref in reports}
            artifacts = research_report.export(db, run, state, {"command":"offline source review"},
                                               as_of_seq=use.as_of_seq)
            eligible = [ref for ref in registered if use.source(ref).status == "ELIGIBLE"]
            verified = json.loads(Path(artifacts["result"]).read_bytes())
            checked = verify_claims(verified, case)
            reviews = (verified.get("enzyme_formal_summary") or {}).get("reviews", [])
            lead = db.execute("""SELECT visible_refs_json,event_cursor FROM v6_decision_tasks t
                JOIN research_contexts c USING(context_ref) WHERE t.run_id=? AND t.scope='run' AND event_cursor<=?
                ORDER BY event_cursor DESC LIMIT 1""", (run, close_seq)).fetchone()
            brief = enzyme_report_projection.endpoint_brief(db, run, use.as_of_seq, json.loads(lead[0]) if lead else [])
            edition = Path(artifacts["report"]).parent
            target = output / "research" / run / str(use.as_of_seq)
            shutil.copytree(edition, target, dirs_exist_ok=True)
            artifacts = {name: str(target / Path(artifacts[name]).name) for name in ("report", "decision", "result")}
            sources = {ref:use.source(ref).provenance_basis["lineage"][0] for ref in eligible}
            return {"expected_claims_verified":checked, "run_id":run, "close_cursor":close_seq, "review_cursor":use.as_of_seq,
                    "card_attestations":registered, "recovered_specifications":eligible,
                    "recovered_cards":{ref:{k:fact.get(k) for k in ("source_role","reference","activity_id",
                        "release_sha256","card_sha256","published_seq")} for ref,fact in sources.items()},
                    "reports":supported, "endpoint_reviews":brief, "visibility_cursor": lead[1] if lead else None,
                    "exported_review_count":len(reviews), "export":artifacts,
                    "source_archive":str(archive), "original_report":str(archive / "research" / run / "REPORT.md")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.archive, args.output), indent=2, ensure_ascii=False))
