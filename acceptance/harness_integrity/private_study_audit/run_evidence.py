"""Read a single run and verify its published artifacts and native callbacks without GX imports."""
from functools import cache
import json
from pathlib import Path
import re
import sqlite3

from .reference import sha


# Only the data/research methods in the archival study may justify a zero-generation judgment.
ARCHIVAL = set("""deposited-chain-geometry deposited-backbone-qc deposited-macrocycle-qc
deposited-polymer-record-qc literature-query literature-original literature-page scholarly-search
scholarly-fetch scholarly-page-search scholarly-page-fetch candidate-cohort deposited-region-qc mapped-structure-agreement deposited-block-influence deposited-block-signed""".split())
REF_KEYS = {"ref", "artifact_ref", "source_ref", "source_refs", "artifact_refs", "claim_refs",
            "evidence_refs", "evidence_ref", "data_refs", "metric_refs", "inputs", "sources",
            "report_ref", "target_claim_ref"}
ID = re.compile(r"^gxa_[a-zA-Z0-9]+$")


def refs(obj, active=False):
    if isinstance(obj, dict):
        for k, v in obj.items():
            # An incidental ID in a prose passage, capability, or archived source is not a citation.
            yield from refs(v, k in REF_KEYS)
    elif isinstance(obj, list):
        for v in obj:
            yield from refs(v, active)
    elif active and isinstance(obj, str) and ID.fullmatch(obj):
        yield obj


def texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from texts(item)


def rollouts(folder):
    turns, direct = {}, {}
    for file in folder.rglob("*.jsonl"):
        session = thread = turn = None
        for line in file.open(encoding="utf8"):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                if line.endswith("\n"):
                    raise
                break
            p = event.get("payload", {})
            if event["type"] == "session_meta":
                thread = p.get("id")
                session = {"provider": p.get("model_provider"), "version": p.get("cli_version")}
            elif event["type"] == "turn_context" and thread:
                turn = p.get("turn_id")
                turns[thread, turn] = {**session, "model": p.get("model"), "effort": p.get("effort")}
            elif event["type"] == "event_msg" and p.get("type") == "item_completed" and p.get("thread_id") == thread:
                item = p.get("item", {})
                if item.get("type") == "DynamicToolCall":
                    key = thread, p.get("turn_id"), item.get("id")
                    direct.setdefault(key, {}).update(tool=item.get("tool"), native_status=item.get("status"),
                        native_success=item.get("success"), native_result_hashes=[sha(x["text"].encode())
                        for x in item.get("content_items") or () if isinstance(x, dict) and isinstance(x.get("text"), str)])
            elif event["type"] == "response_item" and thread and turn and p.get("call_id"):
                key = thread, turn, p["call_id"]
                if p.get("type") in ("function_call", "custom_tool_call"):
                    direct.setdefault(key, {}).update(tool=p.get("name"), issued=event.get("timestamp"))
                if p.get("type") in ("function_call_output", "custom_tool_call_output") and key in direct:
                    direct[key]["returned"] = event.get("timestamp")
    return turns, direct


class Study:
    def __init__(self, state, run_id, sessions):
        self.state = state.resolve()
        self.run_id = run_id
        url = (self.state / "gx.db").as_uri() + "?mode=ro"
        self.db = sqlite3.connect(url, uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only=ON")
        self.db.execute("BEGIN")
        self.path_root = (self.state / "artifacts").resolve()
        self.artifacts = {r["artifact_ref"]: r for r in self.db.execute(
            "SELECT * FROM artifacts WHERE run_id=? AND published=1", (run_id,))}
        self.host_turns, self.direct = rollouts(sessions)
        self.turns = {(r["thread_id"], r["turn_id"]): dict(r) for r in self.db.execute("""
            SELECT d.thread_id,d.turn_id,r.role,r.provider,r.model,r.effort,t.scope,u.terminal_status,u.total_tokens
            FROM p0_root_deliveries d JOIN p0_roots r USING(thread_id,run_id)
            LEFT JOIN v6_decision_tasks t ON t.run_id=r.run_id AND t.task_id=r.task_id
            LEFT JOIN p0_root_turn_usage u USING(thread_id,turn_id)
            WHERE d.run_id=? AND d.method='turn/start' AND d.state='acknowledged'""", (run_id,))}
        self.region_selections = {}
        self.calls = []
        for r in self.db.execute("""
            SELECT c.rowid AS seq,c.*,n.request_json FROM p0_root_calls c
            JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
            JOIN p0_roots r USING(thread_id) WHERE r.run_id=? ORDER BY c.rowid""", (run_id,)):
            key = r["thread_id"], r["turn_id"]
            if key not in self.turns or self.turns[key]["provider"] != "openai":
                continue
            host = self.host_turns.get(key, {})
            if (host.get("provider") != "openai" or host.get("version") != "0.169.0"
                    or any(self.turns[key][k] != host.get(k) for k in ("model", "effort"))):
                continue
            request, result = json.loads(r["request_json"]), json.loads(r["result_json"])
            if isinstance(result, dict) and (result.get("decision_refusal") or result.get("accepted") is False
                                            or result.get("error")):
                continue
            envelope = self.direct.get((*key, r["call_id"]), {})
            if request["tool"] not in {"gx_decide_revision", "gx_submit_module_report", "gx_stage_claim"}:
                if not (envelope.get("native_success") and sha(r["result_json"].encode()) in
                        envelope.get("native_result_hashes", ())):
                    continue
            self.calls.append(dict(seq=r["seq"], thread=key[0], turn=key[1], call=r["call_id"],
                                   scope=self.turns[key]["scope"], tool=request["tool"],
                                   args=request["arguments"], result=result))

    @cache
    def raw(self, ref):
        row = self.artifacts.get(ref)
        if not row:
            return None
        path = (self.path_root / row["namespace"] / row["rel_path"]).resolve()
        if not path.is_relative_to(self.path_root) or not path.is_file():
            return None
        raw = path.read_bytes()
        return raw if sha(raw) == row["sha256"] and len(raw) == row["bytes"] else None

    @cache
    def doc(self, ref):
        raw = self.raw(ref)
        if raw:
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {}
            except (UnicodeDecodeError, ValueError):
                pass
        return {}

    def jobs(self):
        jobs, parents = [], {}
        for row in self.db.execute("""SELECT j.job_id,j.status,j.capability_id, m.* FROM jobs j
                LEFT JOIN p0_execution_manifests m USING(job_id) WHERE j.run_id=? ORDER BY j.rowid""", (self.run_id,)):
            aus = row["admission_json"]
            complete = row["completion_json"]
            a = json.loads(aus or "{}")
            c = json.loads(complete or "{}")
            ident = row["job_id"]
            a_ok = bool(aus and sha(aus.encode()) == row["admission_sha256"] and a.get("run_id") == self.run_id
                        and a.get("job_id") == ident)
            c_ok = bool(complete and sha(complete.encode()) == row["completion_sha256"]
                        and c.get("job_id") == ident and c.get("admission_sha256") == row["admission_sha256"])
            inputs = {i["artifact_ref"] for i in a.get("inputs", []) if self.raw(i["artifact_ref"]) is not None
                      and self.artifacts[i["artifact_ref"]]["sha256"] == i["sha256"]}
            a_ok = a_ok and len(inputs) == len({i["artifact_ref"] for i in a.get("inputs", [])})
            outputs = []
            for item in c.get("outputs", []):
                ref = item["artifact_ref"]
                ok = (self.raw(ref) is not None and self.artifacts[ref]["sha256"] == item["sha256"]
                      and self.artifacts[ref]["job_id"] == ident)
                if a_ok and c_ok and ok and row["status"] == "SUCCEEDED":
                    parents[ref] = inputs
                    if (a.get("capability") or {}).get("id") == "deposited-region-qc":
                        value = a.get("parameters", {}).get("selection")
                        if isinstance(value, str):
                            self.region_selections[ref] = json.loads(value)
                outputs.append({"ref": ref, "sha256": item["sha256"], "kind": item.get("kind"), "verified": ok})
            method = a.get("capability", {}).get("id")
            jobs.append(dict(job=ident, method=method or row["capability_id"], status=row["status"],
                             admission_verified=a_ok and method == row["capability_id"],
                             completion_verified=c_ok, outputs=outputs, original_inputs=sorted(inputs)))
        return jobs, parents

    def closure(self, question):
        row = self.db.execute("""SELECT g.*,r.status AS run_status,r.project_ref,w.run_key FROM v6_goals g
                JOIN runs r USING(run_id) LEFT JOIN p0_workspace_runs w USING(run_id) WHERE g.run_id=?""",
                (self.run_id,)).fetchone()
        why = []
        if not row:
            return {"verified": False, "missing": ["registered run_id"]}, {}
        ref = row["stop_decision_ref"]
        record = dict(verified=False, run_id=self.run_id, run_key=row["run_key"], goal_status=row["status"],
                      run_status=row["run_status"], stop_decision_ref=ref, question_sha256=sha(row["goal"].strip().encode()))
        if (row["project_ref"], row["run_key"]) != ("industrial-enzyme-immobilization", "ispetase-industrial-immobilization-01"):
            why.append("correct public project and registered Run key")
        if row["goal"].strip() != question.strip():
            why.append("matching public question")
        if row["status"] != "CLOSED" or row["run_status"] != "STOPPED":
            why.append("natural CLOSED Goal and STOPPED Run")
        d = self.db.execute("SELECT * FROM v6_decisions WHERE decision_ref=? AND run_id=?", (ref, self.run_id)).fetchone()
        if not d:
            return {**record, "missing": why + ["adopted closing decision"]}, {}
        receipt = json.loads(d["receipt_json"])
        original = self.doc(ref)
        req = json.loads(d["request_json"])
        if not original or original not in [req.get("decision"), req.get("original_decision")]:
            why.append("byte-verified authored decision")
        if receipt.get("decision_ref") != ref or receipt.get("outcome") != "adopted":
            why.append("adopted original decision receipt")
        closed_ops = [op for op in receipt.get("resolved_ops", ()) if op.get("spec", {}).get("op") == "close_run"
                      and op.get("op_digest") == row["stop_op_digest"]]
        end = [r["event_id"] for r in self.db.execute(
            "SELECT * FROM events WHERE run_id=? AND kind='v6.run.closed'", (self.run_id,))
            if json.loads(r["payload_json"]) == {"decision_id": ref, "op_digest": row["stop_op_digest"]}]
        if not closed_ops or len(end) != 1:
            why.append("matching stop operation and closure event")
        key = d["thread_id"], d["turn_id"], d["call_id"]
        call = next((c for c in self.calls if (c["thread"], c["turn"], c["call"]) == key
                     and c["tool"] == "gx_decide_revision" and c["result"].get("decision_ref") == ref), None)
        envelope = self.direct.get(key, {})
        if not call or not envelope.get("returned") or envelope.get("tool") != "gx_decide_revision":
            why.append("official acknowledged closing tool and returned decision receipt")
        callback_delivery = ("returned_successfully" if envelope.get("native_success") else
                             "host_did_not_confirm_success; GX adoption verified separately")
        record.update(verified=not why, missing=why, callback_delivery=callback_delivery, closure_events=end, official_closing_envelope=envelope,
                      closing_thread=key[0], closing_turn=key[1], closing_call=key[2],
                      stop_op_digest=row["stop_op_digest"], closing_call_seq=call["seq"] if call else None)
        return record, original

    def descendants(self, initial, parents):
        todo, checked = list(initial), set()
        while todo:
            ref = todo.pop()
            if ref in checked or self.raw(ref) is None:
                continue
            checked.add(ref)
            todo.extend(parents.get(ref, ()))
            if self.artifacts[ref]["kind"] in {"v6_claim_proposal", "module_report_bundle", "v62_evidence_review",
                                               "v62_source_extraction", "research_decision"}:
                todo.extend(refs(self.doc(ref)))
        return checked


def trace(call):
    return {k: call[k] for k in ("seq", "thread", "turn", "call", "scope", "tool")}


def catalog(calls):
    first = next((c for c in calls if c["scope"] == "run" and c["tool"] == "gx_query_catalog"
                  and c["args"].get("kind") == "all"), None)
    committed = next((c for c in calls if c["scope"] == "run" and c["tool"] in {
        "gx_decide_revision", "gx_open_module", "gx_select_capability"}), None)
    verified = bool(first and committed and first["seq"] < committed["seq"])
    return dict(verified=verified, missing=[] if verified else ["successful Lead catalog overview before first action"],
                first_overview=trace(first) if first else None, first_action=trace(committed) if committed else None)


def topics(study):
    published = {json.loads(r["payload_json"])["hint_id"]: (r["event_id"], json.loads(r["payload_json"]))
                 for r in study.db.execute("SELECT * FROM events WHERE run_id=? AND kind='research.topic.message'",
                                           (study.run_id,))}
    deliveries = []
    for c in study.calls:
        res = c["result"]
        if c["tool"] != "gx_task_context" or not isinstance(res, dict):
            continue
        for topic in res.get("research_topics", []):
            for entry in topic.get("entries", []):
                hid = entry.get("hint_id")
                if hid not in published:
                    continue
                event, sent = published[hid]
                if sent["sender_scope"] == c["scope"] or not c["scope"]:
                    continue
                sender_call = next((s for s in study.calls if s["scope"] == sent["sender_scope"]
                                    and s["seq"] < c["seq"] and isinstance(s["result"], dict)
                                    and s["result"].get("hint_id") == hid and s["result"].get("event_id") == event), None)
                if not sender_call:
                    continue
                deliveries.append(dict(sender_call=trace(sender_call), message_event=event, hint_id=hid, sender=sent["sender_scope"],
                                       receiver=c["scope"], topic=topic["topic"], read=trace(c),
                                       interpretation=sent.get("interpretation"), source_refs=sent.get("source_refs", [])))
    return {"published": len(published), "cross_scope_reads": deliveries}
