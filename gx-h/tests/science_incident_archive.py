"""Pinned sealed incidents used by the two CPU research-report replay entry points."""
import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3

from gx_core.artifacts import ArtifactService


MANIFEST = Path(__file__).with_name("fixtures") / "science_incidents.json"


def incident(name):
    return json.loads(MANIFEST.read_bytes())[name]


def verify_archive(archive, case):
    run = case["run_id"]
    ledger = archive / "gx.db"
    result = archive / "research" / run / "result.json"
    for path in (ledger, result, result.with_name("REPORT.md")):
        if not path.is_file():
            raise FileNotFoundError(f"MISSING_SEALED_ARCHIVE: {path}")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        closed = conn.execute("SELECT 1 FROM events WHERE run_id=? AND event_id=? AND kind='v6.run.closed'",
                              (run, case["close_cursor"])).fetchone()
        if not closed or hashlib.sha256(result.read_bytes()).hexdigest() != case["original_result_sha256"]:
            raise ValueError(f"INCIDENT_MISMATCH: run, close cursor or sealed report differs for {run}")
        if not (archive / "artifacts").is_dir():
            raise FileNotFoundError(f"MISSING_SEALED_ARCHIVE: {archive / 'artifacts'}")
        assets = ArtifactService(conn)
        for ref, expected in case["sealed_inputs"].items():
            row = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                               (run, ref)).fetchone()
            if row is None or not assets.path_of(ref).is_file():
                raise FileNotFoundError(f"MISSING_SEALED_ARCHIVE: {ref} in {archive}")
            if row[0] != expected or not assets.verify(ref)["ok"]:
                raise ValueError(f"INCIDENT_MISMATCH: sealed artifact {ref}")


def verify_claims(result, case):
    """Match a whole scoped row for each expectation, including valid zero observations."""
    checked = []
    for expectation in case["claims"]:
        rows = result
        for key in expectation["collection"]:
            rows = rows[key]
        expected = expectation["fields"]
        if not any(all(key in row and row[key] == value for key, value in expected.items()) for row in rows):
            raise ValueError(f"INCIDENT_CLAIM_MISSING: {case['run_id']} {expected}")
        checked.append(expected)
    return checked
