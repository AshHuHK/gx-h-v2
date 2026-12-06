"""Re-evaluate a sealed Run from a private CPU replica, preserving its original export."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from science_incident_archive import incident, verify_archive, verify_claims

from gx_core.p0 import macrocycle_assessment, research_report, v62_reports, v62_sources, v621_policy


def replay(archive, run_id, destination):
    archive = archive.resolve()
    destination = destination.resolve()
    if destination.is_relative_to(archive):
        raise ValueError("Write the correction outside the original archive")
    case = incident("macrocycle")
    if case["run_id"] != run_id:
        raise ValueError(f"INCIDENT_MISMATCH: expected {case['run_id']}, received {run_id}")
    verify_archive(archive, case)
    old_directory = archive / "research" / run_id
    old = json.loads((old_directory / "result.json").read_bytes())
    cursor = old["closure"]["closed_event"]
    watched = [archive / "gx.db", old_directory / "REPORT.md", old_directory / "result.json"]

    def hashes():
        return {str(p.name): hashlib.sha256(p.read_bytes()).hexdigest() for p in watched}

    before = hashes()
    destination.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        replica = Path(tmp)
        with sqlite3.connect((archive / "gx.db").as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(replica / "gx.db") as target:
                source.backup(target)
        for name in ("artifacts", "runs", "threads"):
            if (archive / name).is_dir():
                shutil.copytree(archive / name, replica / name)
        with sqlite3.connect((replica / "gx.db").as_uri() + "?mode=ro", uri=True, isolation_level=None) as conn:
            conn.row_factory = sqlite3.Row
            files = research_report.export(conn, run_id, replica, old["invocation"], as_of_seq=cursor)
            checkpoints = {}
            for (event,) in conn.execute("SELECT event_id FROM events WHERE run_id=? AND kind='v62.counterevidence.flagged' AND event_id<=?", (run_id, cursor)).fetchall():
                for point in (event - 1, event):
                    query = v62_sources.EvidenceQuery(conn, run_id, point, v621_policy.pinned(conn, run_id), "LEAD")
                    claims = macrocycle_assessment.projections(query)
                    counterevidence = v62_reports.substantive_counterevidence(conn, run_id, scope="run",
                        goal_version=old["goal_version"], through_cursor=point)
                    checkpoints[point] = {"closure_revision": macrocycle_assessment.revision(claims, None),
                        "flag_refs": [r["flag_ref"] for r in counterevidence if r.get("flag_ref")]}
            brief_projections = []
            snapshots = conn.execute("""SELECT event_cursor,snapshot_json FROM research_contexts WHERE run_id=?
                    AND event_cursor<=? AND json_extract(snapshot_json,'$.scope')='run'
                    ORDER BY event_cursor,context_ref""", (run_id, cursor)).fetchall()
            for event, raw in snapshots:
                if event not in checkpoints and event != snapshots[-1][0]:
                    continue
                snapshot = json.loads(raw)
                macrocycle_assessment.attach_brief(conn, snapshot)
                brief_projections.append({"cursor": event, "frozen_closure_revision": snapshot.get("frozen_closure_revision"),
                    "visible_job_ids": sorted(n["job_id"] for n in snapshot["nodes"] if n.get("result_ref") and n.get("job_id")),
                    "scope_revisions": [c["assessment_revision"] for c in snapshot.get("closure_assessments", ())]})
        result = json.loads(Path(files["result"]).read_bytes())
        checked = verify_claims(result, case)
        dispositions = result["evidence_table"]["molecule_adjudications"]
        promoted = set(result["promotable_candidates"])
        passing = {r["candidate"] for r in dispositions if r["molecule_verdict"] == "PROMOTABLE"}
        assert promoted == (
            set() if result["promotable_candidates_scope_required"] else passing
        ), "Legacy candidate list disagrees with the scoped verdicts"
        assert all(r["molecule_verdict"] == "PROMOTABLE" for r in dispositions if r["candidate"] in promoted)
        report_revisions = {c["assessment_revision"] for c in result["evidence_table"].get("closure_assessments", ())}
        for view in brief_projections:
            view["visible_in_closing_report"] = len(set(view["scope_revisions"]) & report_revisions)
        version = result["evidence_table_digest"]
        out = destination / version
        shutil.copytree(Path(files["result"]).parent, out, dirs_exist_ok=True)
    assert hashes() == before and result["final_decision"]["decision_ref"] == old["final_decision"]["decision_ref"]
    summary = dict(
        expected_claims_verified=checked, run_id=run_id, through_cursor=cursor, evidence_revision=version, directory=str(out),
        original_hashes=before, counterevidence_checkpoints=checkpoints, reconstructed_briefs=brief_projections, elapsed_seconds=time.monotonic() - start,
        previous_promotable_candidates=old["promotable_candidates"], promotable_candidates=result["promotable_candidates"],
        decision_ref=result["final_decision"]["decision_ref"], lead_selection=result["final_decision"]["rendered"]["reason"],
        closure_assessments=len(result["evidence_table"].get("closure_assessments", ())))
    (destination / "replay.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("archive", type=Path)
    args.add_argument("run_id")
    args.add_argument("destination", type=Path)
    opts = args.parse_args()
    print(json.dumps(replay(opts.archive, opts.run_id, opts.destination), ensure_ascii=False))
