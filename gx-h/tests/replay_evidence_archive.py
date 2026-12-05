"""Cold-export all enacted closes in named sealed stations. Writes only beneath a new directory."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from gx_core.p0 import research_report, schema
from gx_core.persistence import store


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(root):
    files = [root / "gx.db", root / "gx.db-wal", *root.glob("research/*/result.json"),
             *root.glob("research/*/REPORT.md")]
    return {str(p.relative_to(root)): digest(p) for p in files if p.is_file()}


def scientific_fingerprint(conn):
    """Verify all original events, close cursors, frozen policy and Goal state across clone preparation."""
    results = {}
    for name, query in (
        ("events", "SELECT * FROM events ORDER BY event_id"),
        ("runs", "SELECT run_id,status,inputs_json FROM runs ORDER BY run_id"),
        ("goals", "SELECT run_id,status,goal_version FROM v6_goals ORDER BY run_id"),
        ("closes", "SELECT event_id,run_id,payload_json FROM events WHERE kind='v6.run.closed' ORDER BY event_id"),
    ):
        digest = hashlib.sha256()
        rows = 0
        for row in conn.execute(query):
            digest.update((json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            rows += 1
        results[name] = {"rows": rows, "sha256": digest.hexdigest()}
    return results


def prepare_reader_clone(db):
    # Apply the same versioned DDL used by the production store. The replay has no work to recover.
    with closing(sqlite3.connect(db, isolation_level=None)) as writable:
        writable.row_factory = sqlite3.Row
        before = scientific_fingerprint(writable)
        store.ensure_schema(writable)
        schema.install(writable)
        if scientific_fingerprint(writable) != before:
            raise AssertionError("Private clone initialization changed recorded events, close cursors or frozen inputs")
        return before


def replay(original, dest):
    before = fingerprint(original)
    runs = []
    with tempfile.TemporaryDirectory() as temp:
        clone = Path(temp) / "state"
        clone.mkdir()
        for name in ("gx.db", "gx.db-wal", "artifacts", "runs", "threads"):
            p = original / name
            if p.is_dir():
                shutil.copytree(p, clone / name)
            elif p.is_file():
                shutil.copyfile(p, clone / name)
        scientific_basis = prepare_reader_clone(clone / "gx.db")
        with closing(sqlite3.connect((clone / "gx.db").as_uri() + "?mode=ro", uri=True,
                                     isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            for rid, state in conn.execute("SELECT run_id,status FROM runs ORDER BY run_id"):
                enacted = conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='v6.run.closed'", (rid,)).fetchone()
                if not enacted:
                    runs.append({"run": rid, "state": state, "enacted_close": False})
                    continue
                close = research_report.completed_close(conn, rid)
                cursor = close["closed_event"]
                prior = original / "research" / rid / "result.json"
                invocation = json.loads(prior.read_bytes()).get("invocation", {}) if prior.is_file() else {}
                if not isinstance(invocation, dict):
                    invocation = {}
                files = research_report.export(conn, rid, clone, invocation, as_of_seq=cursor)
                result, page = Path(files["result"]), Path(files["report"])
                archived = dest / rid
                archived.mkdir(parents=True)
                for f in (result, page):
                    shutil.copyfile(f, archived / f.name)
                facts = json.loads(result.read_bytes())["report_view"]
                # Re-rendering the frozen cursor must reproduce both final documents.
                again = research_report.export(conn, rid, clone, invocation, as_of_seq=cursor)
                for key, f in (("result", result), ("report", page)):
                    if digest(Path(again[key])) != digest(archived / f.name):
                        raise AssertionError(f"Cold replay differed for {rid} at {cursor}")
                runs.append(dict(run=rid, state=state, enacted_close=True, close_seq=cursor,
                                 references=len(facts["references"]), material_counts=facts["material_counts"],
                                 measurements=len(facts["measurements"]), result=digest(result), report=digest(page)))
    if fingerprint(original) != before:
        raise AssertionError(f"Sealed archive changed during replay: {original}")
    return {"archive": str(original), "sealed_sha256": before, "scientific_fingerprint": scientific_basis, "runs": runs}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("state", type=Path, nargs="+")
    args = parser.parse_args()
    roots = [p.resolve(strict=True) for p in args.state]
    out = args.out.resolve()
    if any(out.is_relative_to(p) for p in roots):
        parser.error("choose an output directory outside all sealed archives")
    out.mkdir(parents=True, exist_ok=False)
    summary = []
    for i, p in enumerate(roots):
        summary.append(replay(p, out / str(i)))
        (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        print(p, [(r["run"], r["enacted_close"]) for r in summary[-1]["runs"]], flush=True)
