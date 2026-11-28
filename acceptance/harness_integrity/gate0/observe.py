"""Start or resume one ordinary research Goal and time its actual acknowledged turn and tool receipts."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

HERE = Path(__file__).resolve().parent
OPERATOR = HERE.parents[2]
LAUNCHER = OPERATOR / "acceptance/science_assets/deployment/start_native.py"
EVIDENCE = OPERATOR / "acceptance/harness_refactor/field/evidence.py"
RUN_KEY = "harness-integrity-gate0-rainfall-01"
WINDOW = 60


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, doc):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def stage(work):
    work.mkdir(parents=True, mode=0o700, exist_ok=True)
    inputs = work / "inputs"
    inputs.mkdir(mode=0o700, exist_ok=True)
    for name in ("question.md", "goal.json", "rainfall.json"):
        target = inputs / name
        if target.exists() and digest(target) != digest(HERE / name):
            raise ValueError("Smoke material changed: " + name)
        if not target.exists():
            shutil.copyfile(HERE / name, target)
    return inputs


def inspect(path, seen, elapsed):
    if not path.exists():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        try:
            run = conn.execute("SELECT g.run_id,g.status goal_status,r.status run_status FROM v6_goals g JOIN runs r USING(run_id)").fetchone()
            if not run:
                return
            rid = run["run_id"]
            seen["run"] = dict(run)
            for row in conn.execute("""SELECT d.thread_id,d.turn_id,r.role,u.terminal_status,u.total_tokens
                    FROM p0_root_deliveries d JOIN p0_roots r USING(run_id,thread_id)
                    LEFT JOIN p0_root_turn_usage u USING(thread_id,turn_id)
                    WHERE d.run_id=? AND d.method='turn/start' AND d.state='acknowledged' ORDER BY d.rowid""", (rid,)):
                key = row["turn_id"]
                entry = seen["turns"].setdefault(key, dict(thread_id=row["thread_id"], turn_id=key, role=row["role"],
                    acknowledged_at=now(), acknowledged_seconds=round(elapsed,3)))
                if row["terminal_status"] and not entry.get("terminal_status"):
                    entry.update(terminal_status=row["terminal_status"], terminal_observed_at=now(),
                                 terminal_observed_seconds=round(elapsed,3))
                if row["total_tokens"] is not None:
                    entry["recorded_total_tokens"] = row["total_tokens"]
            for row in conn.execute("""SELECT r.role,c.thread_id,c.turn_id,c.call_id,c.result_json,
                           json_extract(n.request_json,'$.tool') tool
                    FROM p0_roots r JOIN p0_root_calls c USING(thread_id)
                    LEFT JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
                    WHERE r.run_id=? ORDER BY c.rowid""", (rid,)):
                key = row["thread_id"] + "/" + row["call_id"]
                if key in seen["callbacks"]:
                    continue
                body = json.loads(row["result_json"])
                entry = {k:row[k] for k in ("role","thread_id","turn_id","call_id","tool")}
                entry.update(observed_at=now(),observed_seconds=round(elapsed,3),
                             result_sha256=hashlib.sha256(row["result_json"].encode()).hexdigest(),
                             result_bytes=len(row["result_json"].encode()),
                             refusal=isinstance(body,dict) and bool(body.get("decision_refusal") or body.get("error")
                                 or body.get("isError") is True or body.get("success") is False
                                 or body.get("accepted") is False))
                seen["callbacks"][key] = entry
            seen["jobs"] = conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc) and "locked" not in str(exc):
                raise


def operator_helpers():
    for helper in (LAUNCHER, EVIDENCE, OPERATOR / "acceptance/v623/oauth/host.py",
                   OPERATOR / "acceptance/v623/live/deployment.py", OPERATOR / "acceptance/v622/public/funding.py"):
        if not helper.is_file():
            raise ValueError(f"Missing Gate-0 operator helper: {helper}")
    return {"launcher_sha256": digest(LAUNCHER), "rollout_reader_sha256": digest(EVIDENCE)}


def official_history(work, snapshot):
    spec = importlib.util.spec_from_file_location("gate0_rollout_reader", EVIDENCE)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    for (thread, turn), facts in reader.rollouts(work).items():
        entry = snapshot["turns"].get(turn)
        if entry and entry["thread_id"] == thread:
            entry["official_session"] = facts
    # Match by all three native identifiers, storing only the envelope timestamps.
    for log in (work / "codex/sessions").rglob("*.jsonl"):
        thread = turn = None
        with log.open() as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    if not line.endswith("\n"):
                        break
                    raise
                fields = item.get("payload", {})
                if item.get("type") == "session_meta":
                    thread = fields.get("id")
                elif item.get("type") == "turn_context":
                    turn = fields.get("turn_id")
                elif item.get("type") == "event_msg" and fields.get("type") == "item_completed":
                    native = fields.get("item", {})
                    if native.get("type") != "DynamicToolCall" or fields.get("thread_id") != thread:
                        continue
                    callback = snapshot["callbacks"].get(thread + "/" + native.get("id", "")) if thread else None
                    if not callback or callback["turn_id"] != fields.get("turn_id") or native.get("tool") != callback["tool"]:
                        continue
                    result_matches = any(isinstance(x.get("text"), str) and
                        hashlib.sha256(x["text"].encode()).hexdigest() == callback["result_sha256"]
                        for x in native.get("content_items") or [] if isinstance(x, dict))
                    callback.update(official_tool=native.get("tool"), official_result_at=item.get("timestamp"),
                                    official_success=native.get("success") is True and native.get("status") == "completed",
                                    official_result_matches=result_matches)
                elif item.get("type") == "response_item" and fields.get("call_id") and thread:
                    callback = snapshot["callbacks"].get(thread + "/" + fields["call_id"])
                    if callback and callback["turn_id"] == turn:
                        if fields.get("type") in ("function_call","custom_tool_call"):
                            callback["official_tool"] = fields.get("name")
                            callback["official_call_at"] = item["timestamp"]
                        if fields.get("type") in ("function_call_output","custom_tool_call_output"):
                            callback["official_result_at"] = item["timestamp"]


def next_record(work, resume):
    if not resume:
        return work / "first-observation.json"
    n = 1
    while True:
        name = "resume-observation.json" if n == 1 else f"resume-observation-{n:03d}.json"
        path = work / name
        if not path.exists():
            return path
        n += 1


def grade(snapshot):
    fresh_turns = set(snapshot["turns"]) - set(snapshot.get("prior_turns", ()))
    timed = {tid for tid in fresh_turns if snapshot["turns"][tid]["acknowledged_seconds"] <= WINDOW}
    paired = [row for key, row in snapshot["callbacks"].items() if row["turn_id"] in timed
              and key not in snapshot.get("prior_callbacks",()) and row["tool"] and not row["refusal"]
              and row.get("official_success") is not False and row["observed_seconds"] <= WINDOW]
    snapshot["gate_0"] = {"acknowledged_turn_with_named_successful_callback_within_window":bool(paired),
                          "matching_calls":[row["call_id"] for row in paired],
                          "confirmed_by_official_rollout":[row["call_id"] for row in paired
                               if snapshot["turns"][row["turn_id"]].get("official_session",{}).get("provider") == "openai"
                               and row.get("official_tool") == row["tool"] and row.get("official_result_at") and row.get("official_success")
                               and row.get("official_result_matches")],
                          "terminal_turn_observed_within_window":any(
                              snapshot["turns"][t].get("terminal_observed_seconds", WINDOW+1) <= WINDOW for t in timed)}


def observe(args):
    work, release = args.work.resolve(), args.site.resolve()
    helpers = operator_helpers()
    inputs = stage(work)
    git = ["git", "-C", str(release)]
    sha = subprocess.check_output([*git, "rev-parse", "--verify", args.candidate+"^{commit}"],text=True).strip()
    for tree in ("bin", "gx-h", "release-assets"):
        subprocess.run([*git,"diff","--quiet",sha,"--",tree],check=True)
    binary = release / "vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
    pin = json.loads((release / "release-assets/lock.json").read_bytes())["linux_x64"]["binary_sha256"]
    if digest(binary) != pin:
        raise ValueError("Official host differs from deployment pin")
    state = work / "state"
    db = state / "gx.db"
    if args.prepare:
        return {"status":"PREPARED","model_turns_started":0, "candidate":sha,"host_sha256":pin, **helpers}
    record = next_record(work, args.resume)
    if record.exists() or (db.exists() and not args.resume):
        raise ValueError("Existing Gate-0 record; retain first attempt and the same Run")
    cli = [str(release/".venv/bin/python"),"-B",str(LAUNCHER),
           str(release),str(binary),str(work),"research","--state",str(state),"--timeout",str(args.drive_timeout)]
    if args.resume:
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as conn:
            rows = conn.execute("SELECT g.run_id,w.run_key FROM v6_goals g JOIN p0_workspace_runs w USING(run_id)").fetchall()
            if len(rows) != 1 or rows[0][1] != RUN_KEY:
                raise ValueError("Resume requires the original registered rainfall Goal")
            rid = rows[0][0]
        cli += ["--run-id",rid]
    else:
        cli += ["--run-key",RUN_KEY,"--goal-file",str(inputs/"question.md"),"--goal-config",str(inputs/"goal.json")]
    # An exclusive reservation protects first evidence if two operators open the same study.
    record.touch(exist_ok=False)
    snapshot = {**helpers, "candidate":sha, "host_sha256":pin,"route":"stock Codex ChatGPT OAuth through Clash",
                "run_key":RUN_KEY, "mode":"resume" if args.resume else "first", "window_seconds":WINDOW,
                "materials":{p.name:digest(p) for p in inputs.iterdir()},
                "turns":{},"callbacks":{},"data_source":"read-only GX SQLite; first observed UTC and monotonic elapsed"}
    if args.resume:
        inspect(db,snapshot,0)
        snapshot["prior_turns"] = list(snapshot["turns"])
        snapshot["prior_callbacks"] = list(snapshot["callbacks"])
    save(record, snapshot)
    start = time.monotonic()
    snapshot["invoked_at"] = now()
    previous = None
    with (work/(record.stem+".stdout")).open("wb") as out, (work/(record.stem+".stderr")).open("wb") as err:
        proc = subprocess.Popen(cli,cwd=release,stdout=out,stderr=err)
        while True:
            elapsed = time.monotonic()-start
            inspect(db,snapshot,elapsed)
            current = (len(snapshot["turns"]), len(snapshot["callbacks"]), snapshot.get("jobs"),
                       sum(bool(t.get("terminal_status")) for t in snapshot["turns"].values()),
                       snapshot.get("run", {}).get("goal_status"))
            if current != previous:
                save(record, snapshot)
                previous = current
            if proc.poll() is not None:
                break
            time.sleep(0.1)
    snapshot.update(exit_code=proc.returncode, exited_at=now(), elapsed_seconds=round(time.monotonic()-start,3))
    official_history(work, snapshot)
    grade(snapshot)
    save(record,snapshot)
    return snapshot


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site",type=Path)
    parser.add_argument("candidate")
    parser.add_argument("work",type=Path)
    parser.add_argument("--drive-timeout", type=int, default=600,
                        help="Bound the ordinary driver separately from the fixed 60-second observation window.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare",action="store_true")
    mode.add_argument("--resume",action="store_true")
    print(json.dumps(observe(parser.parse_args()),indent=2))
