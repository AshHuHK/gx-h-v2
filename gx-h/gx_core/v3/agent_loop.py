"""Real Autonomous Research AgentLoop for GX v3 (DeepSeek Harness + Codex-Native style).

Features:
  - True multi-turn autonomous loop driven by ANY OpenAI/Kimi/DeepSeek-compatible LLM over mandatory
    Clash proxy (`http://127.0.0.1:7890`) OR any pluggable callable for deterministic testing.
  - Real child subagent execution: `gx_delegate` spawns and runs a real child `AgentLoop` (including
    physically isolated `blind=True` reviewer seats!), delivering its result back to the parent.
  - Durable SQLite WAL turn persistence: crash/restart resumes cleanly from the last completed turn
    without losing conversation history or re-running finished jobs.
  - Live PI steering (`send_pi_message`) + automatic async ComputeEngine outbox wakeups.
  - ZERO artificial task/step caps by default (`max_turns=None` = unlimited scientific autonomy).
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store, strict_json_dumps, strict_json_loads
from .catalog import build_ambient_station_snapshot, v3_limits_provider
from .evidence import compact_publish_receipt, fold_with_provenance, scan_all_events
from .session import CLASH_HTTP_PROXY, ResearchSession, sync_steer_inbox

SYSTEM_PROMPT_LEAD = (
    "You are an autonomous Principal Investigator / Scientific Lead working with GX v3. "
    "Use native shell and editing freely, and use GX whenever managed computation, verified memory, "
    "provenance or parallel investigation helps. "
    "Request independent blind review only when its findings could change a scientific decision, "
    "using deterministic checks for routine verification. "
    "Note that blind=True seats run in a CPU-only offline sandbox (suitable for logic, statistics, "
    "denominator, and leakage audits, not GPU or 3D molecular relaxation). "
    "Treat reviewer estimates as independent hypotheses and combine quantitative predictions "
    "only when relevant validation supports the weighting. "
    "Think like a rigorous scientist: test rival hypotheses, inspect data/units/denominators directly, "
    "preserve cross-model disagreements, and never fabricate results. "
    "Optional gx_delegate(base='.'|'cp_...', session='resume'|'fork:<seat>') gives isolated branch workspaces, recoverable checkpoints, and warm continuation."
)

SYSTEM_PROMPT_BLIND = (
    "You are an independent BLIND reviewer seat running in a physically isolated offline sandbox. "
    "Inspect ONLY the files in $GX_BLIND_BUNDLE using gx_exec, write any outputs to $GX_BLIND_OUT, "
    "and send your honest, unvarnished evaluation back to 'lead' via gx_send."
)


class OpenAICompatibleLLM:
    """Pure-stdlib Chat Completions tool-calling client strictly routed through Clash proxy."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        self.model = model
        self.api_key = api_key or os.environ.get("GX_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("KIMI_API_KEY") or ""
        self.base_url = (base_url or os.environ.get("GX_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.timeout_seconds = float(timeout_seconds)

    def __call__(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, seat_id: str) -> dict[str, Any]:
        url = self.base_url if self.base_url.endswith("/chat/completions") else f"{self.base_url}/chat/completions"
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            http_p = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or CLASH_HTTP_PROXY
            https_p = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or http_p
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": http_p, "https": https_p}))
        openai_tools = [
            {
                "type": "function",
                "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t["inputSchema"]},
            }
            for t in tools
        ]
        body = {"model": self.model, "messages": messages, "tools": openai_tools, "tool_choice": "auto"}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        with opener.open(req, timeout=self.timeout_seconds) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        tcalls = []
        for tc in msg.get("tool_calls") or ():
            fn = tc.get("function") or {}
            raw_args, parsed_args, parse_error = fn.get("arguments"), {}, None
            if isinstance(raw_args, Mapping):
                parsed_args = dict(raw_args)
            elif isinstance(raw_args, str) and raw_args:
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, Mapping):
                        parsed_args = dict(loaded)
                    else:
                        parse_error = f"tool arguments must be a JSON object, got {type(loaded).__name__}"
                except Exception as exc:
                    parse_error = f"malformed JSON arguments: {exc}"
            elif raw_args not in (None, ""):
                parse_error = f"unsupported arguments type: {type(raw_args).__name__}"
            tcalls.append({
                "id": str(tc.get("id") or f"tc_{len(tcalls)}"), "name": str(fn.get("name") or ""), "arguments": parsed_args,
                **({"raw_arguments": raw_args} if isinstance(raw_args, str) else {}),
                **({"parse_error": parse_error} if parse_error else {}),
            })
        return {
            "content": str(msg.get("content") or ""), "tool_calls": tcalls,
            **{k: msg[k] for k in ("reasoning_content", "reasoning", "refusal") if k in msg and msg[k] is not None},
        }


class ResearchAgentLoop:
    """Turn-by-turn durable autonomous scientific brain loop with real child subagent execution & crash resume."""

    def __init__(
        self,
        session: ResearchSession,
        llm: Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]] | Any,
        *,
        issue: str = "default",
        system_prompt: str | None = None,
    ) -> None:
        self.session = session
        self.llm = llm
        self.issue = issue
        self.system_prompt = system_prompt or SYSTEM_PROMPT_LEAD
        # Wire real child agent execution into gx_delegate!
        self.session.set_child_runner(self._run_child_seat)

    def _call_llm(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], seat_id: str) -> dict[str, Any]:
        try:
            return self.llm(messages, tools, seat_id=seat_id)
        except TypeError:
            return self.llm(messages, tools)

    def _reconstruct_messages(self, seat_id: str, initial_prompt: str, *, blind: bool) -> tuple[list[dict[str, Any]], set[int]]:
        """Reconstruct exact conversation history & delivered inbox event IDs from SQLite (crash-safe + epoch-scoped)."""
        sys_msg = SYSTEM_PROMPT_BLIND if blind else self.system_prompt
        if not blind and seat_id == "lead":
            snap = build_ambient_station_snapshot(
                self.session.catalog, gpu_allocator=self.session.engine.gpu_allocator, task=initial_prompt,
            )
            sys_msg = f"{sys_msg}\n\n{snap}"
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_msg}]
        seat = self.session._seat(seat_id)
        min_eid = 0 if (seat_id == "lead" or seat.get("session_mode") == "resume") else int(seat.get("opened_event_id") or 0)
        all_evs = scan_all_events(self.session.store, self.session.run_id)
        turns = [
            ev for ev in all_evs
            if ev["kind"] == "agent.message" and ev["payload"].get("seat_id") == seat_id and int(ev["event_id"]) >= min_eid
        ]
        delivered_ids: set[int] = set()
        if turns:
            for ev in turns:
                messages.append(dict(ev["payload"]["message"]))
                for deid in ev["payload"].get("delivered_event_ids") or ():
                    delivered_ids.add(int(deid))
            # Ack any outbox entries already persisted into agent.message before a crash (prevents stranded outbox!)
            self._ack_delivered_outbox(seat_id, delivered_ids)
            # Crash-resume repair: if last stored turn is an assistant message with unresolved tool_calls,
            # recover matching job/idempotency output OR synthesize a tool reply so LLM API NEVER returns 400!
            self._repair_dangling_tool_calls(seat_id, messages, blind=blind)
            # If caller resumed with a genuinely new prompt/follow-up instruction, append it cleanly!
            first_user = next((m.get("content") for m in messages if m.get("role") == "user"), None)
            if initial_prompt and initial_prompt.strip() and initial_prompt != first_user and messages[-1].get("content") != initial_prompt:
                follow = {"role": "user", "content": initial_prompt}
                self._append_msg(seat_id, follow)
                messages.append(follow)
            return messages, delivered_ids
        user_msg = {"role": "user", "content": initial_prompt}
        self._append_msg(seat_id, user_msg)
        messages.append(user_msg)
        return messages, delivered_ids

    def _repair_dangling_tool_calls(self, seat_id: str, messages: list[dict[str, Any]], *, blind: bool) -> None:
        if not messages:
            return
        # Find trailing assistant message with tool_calls (possibly followed by partial tool replies)
        asst_idx: int | None = None
        seen_reply_ids: set[str] = set()
        for idx in range(len(messages) - 1, -1, -1):
            m = messages[idx]
            if m.get("role") == "tool" and m.get("tool_call_id"):
                seen_reply_ids.add(str(m["tool_call_id"]))
                continue
            if m.get("role") == "assistant" and m.get("tool_calls"):
                asst_idx = idx
            break
        if asst_idx is None:
            return
        if not blind:
            try:
                self.session._reconcile_and_pump()
            except Exception:
                pass
        for tc in messages[asst_idx].get("tool_calls") or ():
            tcid = str(tc.get("id") or "")
            if not tcid or tcid in seen_reply_ids:
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
            tname = str(fn.get("name") or "")
            raw_a = fn.get("arguments")
            try:
                parsed_a = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (dict(raw_a) if isinstance(raw_a, Mapping) else {})
            except Exception:
                parsed_a = {}
            tc_op = str(parsed_a.get("op_id") or f"tc:{seat_id}:{tcid}")
            recovered: dict[str, Any] = {"status": "not_executed_before_interruption", "tool": tname}
            # Match durable job/idempotency STRICTLY by exact per-tool-call op_id (never cross-attribute unrelated jobs!)
            if not blind and tname == "gx_run":
                row = self.session.store.conn.execute(
                    "SELECT job_id, status, completion_ref FROM jobs WHERE run_id=? AND op_id=? LIMIT 1",
                    (self.session.run_id, tc_op),
                ).fetchone()
                if row is not None:
                    recovered["status"] = "recovered_after_interruption"
                    recovered["job_id"] = row["job_id"]
                    recovered["job_status"] = row["status"]
                    if row["completion_ref"]:
                        comp = self.session.artifacts.read_json(str(row["completion_ref"]), run_id=self.session.run_id)
                        recovered["completion_ref"] = row["completion_ref"]
                        recovered["scientific_verdict"] = comp.get("scientific_verdict")
                        recovered["outputs"] = {k: v.get("artifact_ref") for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)}
                else:
                    idem_row = self.session.store.conn.execute(
                        "SELECT response_json FROM idempotency WHERE run_id=? AND op_id=? AND response_json IS NOT NULL LIMIT 1",
                        (self.session.run_id, tc_op),
                    ).fetchone()
                    if idem_row is not None:
                        try:
                            saved = strict_json_loads(idem_row["response_json"], require_object=True)
                            outs_s = saved.get("outputs") if isinstance(saved.get("outputs"), Mapping) else {}
                            chk_e = [{"origin_run": self.session.run_id, "ref": str(r)} for r in outs_s.values() if r] + ([{"origin_run": self.session.run_id, "ref": str(saved["artifact_ref"])}] if saved.get("artifact_ref") else [])
                            if chk_e:
                                from .evidence import resolve_validity
                                blob_ok = True
                                for ce in chk_e:
                                    try:
                                        self.session.artifacts.verify(str(ce["ref"]), run_id=self.session.run_id)
                                    except Exception:
                                        blob_ok = False
                                vst = "UNASSESSED" if not blob_ok else resolve_validity(self.session.store, self.session.artifacts, [self.session.run_id], chk_e)[0]
                                saved["validity"] = vst
                                if vst != "VALID":
                                    saved["status"] = "INVALIDATED_AFTER_INTERRUPTION"
                            recovered = {**saved, "job_status": saved.get("status"), "status": "recovered_after_interruption"}
                        except Exception:
                            pass
            tmsg = {"role": "tool", "tool_call_id": tcid, "name": tname, "content": strict_json_dumps(recovered)}
            self._append_msg(seat_id, tmsg)
            messages.append(tmsg)

    def _append_msg(self, seat_id: str, message: dict[str, Any], *, delivered_event_ids: Sequence[int] = ()) -> int:
        payload: dict[str, Any] = {"seat_id": seat_id, "message": message}
        if delivered_event_ids:
            payload["delivered_event_ids"] = [int(x) for x in delivered_event_ids]
        with self.session.store.tx():
            return self.session.store.append(self.session.run_id, "agent.message", seat_id, payload)

    def _drain_inbox_and_jobs(self, seat_id: str, delivered_ids: set[int], *, blind: bool) -> tuple[list[str], list[int]]:
        """Collect ALL undelivered PI/peer/child messages & completed jobs (NEVER skips mid-turn events!)."""
        seat = self.session._seat(seat_id)
        min_eid = int(seat.get("opened_event_id") or 0) if seat_id != "lead" else 0
        notes: list[str] = []
        new_eids: list[int] = []
        if not blind:
            try:
                self.session._reconcile_and_pump()
            except Exception:
                pass
            for eid_bg, bres in self.session.reap_completed_bg_execs():
                notes.append(f"[Background exec finished]: exec_id={eid_bg} rc={bres.get('returncode')} outputs={[s.get('ref') for s in (bres.get('sealed_outputs') or ())]}")
        for ev in scan_all_events(self.session.store, self.session.run_id):
            eid = int(ev["event_id"])
            if eid < min_eid or eid in delivered_ids:
                continue
            k, p = ev["kind"], ev["payload"]
            if k == "message.sent" and p.get("from") != seat_id and (p.get("to") == seat_id or (not blind and p.get("to") == "all")):
                if self.session.is_stale_sender_message(p): continue
                subs = p.get("submissions") or []
                sub_str = f" submissions={subs}" if subs else ""
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []}{sub_str})")
                new_eids.append(eid)
            elif not blind and k == "job.terminal" and seat_id == "lead":
                notes.append(self.session.format_job_notification(p))
                new_eids.append(eid)
            elif k == "subagent.completed" and p.get("parent") == seat_id:
                tail = str(p.get("output_tail") or p.get("error") or p.get("stderr_tail") or "")[-500:]
                notes.append(f"[Subagent finished]: seat_id={p.get('seat_id')} status={p.get('status')} rc={p.get('returncode')} tail={tail}")
                new_eids.append(eid)
        return notes, new_eids

    def _ack_delivered_outbox(self, seat_id: str, delivered_eids: set[int]) -> None:
        """Ack outbox entries ONLY AFTER the corresponding event has been persisted into the target seat's dialogue."""
        if not delivered_eids:
            return
        acked_any = False
        for ob in self.session.store.pending_outbox(self.session.run_id):
            oeid = int(ob["event_id"])
            if oeid in delivered_eids:
                self.session.store.ack(str(ob["idempotency_key"]))
                acked_any = True
            elif ob["kind"] in ("subagent.spawned", "module.opened") and (ob.get("payload") or {}).get("seat_id") == seat_id:
                self.session.store.ack(str(ob["idempotency_key"]))
                acked_any = True
        if acked_any and seat_id == "lead":
            try:
                sync_steer_inbox(self.session.work_dir, self.session.store, self.session.run_id)
            except Exception:
                pass

    def _has_in_flight_work(self) -> bool:
        row = self.session.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING') LIMIT 1",
            (self.session.run_id,),
        ).fetchone()
        return row is not None or bool(self.session.active_background_children()) or any(h["proc"].poll() is None for h in self.session._bg_execs.values())

    def _run_child_seat(self, child_seat_id: str, question: str, info: dict[str, Any]) -> dict[str, Any]:
        blind = bool(info.get("blind", False))
        refs = list(info.get("refs") or ())
        if blind and info.get("sandbox"):
            prompt = f"Blind review question: {question}\nBundle dir: {info['sandbox']['bundle_dir']}\nFiles: {info['sandbox']['bundle_files']}"
        elif refs:
            prompt = f"Delegated task: {question}\nAttached artifact refs: {refs}"
        else:
            prompt = question
        child_llm = self.llm
        req_model = info.get("model")
        if req_model and isinstance(self.llm, OpenAICompatibleLLM) and str(req_model) != self.llm.model:
            from .mcp_server import resolve_child_route
            rt = resolve_child_route(str(req_model), info.get("effort"), default_model=self.llm.model, default_effort="high")
            api_k = os.environ.get(str(rt.get("api_key_env") or "")) if rt.get("api_key_env") else self.llm.api_key
            child_llm = OpenAICompatibleLLM(model=str(rt["model"]), api_key=api_k, base_url=rt.get("base_url") or self.llm.base_url)
        target_wd = Path(str(info["work_dir"])) if (not blind and info.get("work_dir")) else self.session.work_dir
        if (info.get("background") and threading.current_thread() is not threading.main_thread()) or (target_wd != self.session.work_dir):
            bg_store = open_store(self.session.store.path)
            try:
                bg_arts = ArtifactStore(bg_store, self.session.artifacts.root)
                bg_bud = BudgetLedger(bg_store)
                bg_gpu = GpuAllocator(self.session.engine.gpu_allocator.path) if self.session.engine.gpu_allocator is not None else None
                bg_eng = ComputeEngine(bg_store, bg_arts, bg_bud, self.session.engine.jobs_root, verifier_registry=self.session.engine.verifier_registry, gpu_allocator=bg_gpu, limits_provider=v3_limits_provider)
                bg_sess = ResearchSession(bg_store, bg_arts, bg_bud, bg_eng, run_id=self.session.run_id, work_dir=target_wd, budget_ref=self.session.budget_ref, catalog=None, blind_root=self.session._blind_root, fetch_transport=self.session._fetch_transport, unshare_bin=self.session._unshare_bin)
                try:
                    bg_loop = ResearchAgentLoop(bg_sess, child_llm, issue=self.issue, system_prompt=self.system_prompt)
                    return bg_loop.run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)
                finally:
                    bg_sess.close()
            finally:
                bg_store.close()
        if child_llm is not self.llm:
            return ResearchAgentLoop(self.session, child_llm, issue=self.issue, system_prompt=self.system_prompt).run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)
        return self.run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)

    def cancel_active_jobs(self, *, reason: str = "pi_urgent_cancel") -> dict[str, Any]:
        """Explicitly cancel active jobs and report exact cancelled/failed IDs without hiding errors."""
        cancelled, failed = [], []
        for r in self.session.store.conn.execute(
            "SELECT job_id FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING')",
            (self.session.run_id,),
        ).fetchall():
            jid = str(r["job_id"])
            try:
                done = self.session.engine.cancel(jid, owner="host", reason=reason)
                cancelled.append({"job_id": jid, "status": done["status"]})
            except Exception as exc:
                failed.append({"job_id": jid, "error": f"{type(exc).__name__}: {exc}"})
        return {"cancelled_jobs": cancelled, "failed_cancels": failed}

    def send_pi_message(self, text: str, *, to: str = "lead", refs: Sequence[str] = (), cancel_jobs: bool = False) -> int:
        """Allow PI to steer mid-run (SQLite source of truth + .gx_steer.inbox; never kills GPU jobs unless cancel_jobs=True)."""
        with self.session.store.tx():
            eid = self.session.store.append(
                self.session.run_id, "message.sent", "pi",
                {"issue": self.issue, "from": "pi", "to": to, "text": text, "refs": list(refs), **({"cancel_jobs": True} if cancel_jobs else {})},
            )
            self.session.store.enqueue_outbox(f"pi:{self.session.run_id}:{to}:{eid}", eid)
        try:
            sync_steer_inbox(self.session.work_dir, self.session.store, self.session.run_id, target_seat="lead")
        except Exception:
            pass
        if cancel_jobs:
            self.cancel_active_jobs(reason="pi_urgent_cancel")
        return eid

    def run(
        self, prompt: str, *, seat_id: str = "lead", max_turns: int | None = None,
        wait_for_jobs: bool = True, poll_interval_seconds: float = 0.15, idle_wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run autonomous scientific turns until completion (default `max_turns=None` = zero task limit!)."""
        seat = self.session._seat(seat_id)
        blind, bound_oeid = bool(seat["blind"]), ((int(seat.get("opened_event_id") or 0) or None) if seat_id != "lead" else None)
        tools = self.session.tool_schemas(seat_id=seat_id)
        messages, delivered_ids = self._reconstruct_messages(seat_id, prompt, blind=blind)
        # Ack wakeup outbox entry for spawned child seat once its dialogue started
        if seat_id != "lead":
            self._ack_delivered_outbox(seat_id, delivered_ids | {int(seat.get("opened_event_id") or 0)})

        def _deliver_pending() -> bool:
            notes, new_eids = self._drain_inbox_and_jobs(seat_id, delivered_ids, blind=blind)
            if not notes:
                return False
            note_msg = {"role": "user", "content": "\n".join(notes)}
            self._append_msg(seat_id, note_msg, delivered_event_ids=new_eids)
            delivered_ids.update(new_eids)
            self._ack_delivered_outbox(seat_id, set(new_eids))
            messages.append(note_msg)
            return True

        turn = 0
        last_content = ""
        tool_calls_count = 0
        while max_turns is None or turn < max_turns:
            turn += 1
            _deliver_pending()

            resp = self._call_llm(messages, tools, seat_id)
            content = str(resp.get("content") or "")
            tcalls = list(resp.get("tool_calls") or ())
            last_content = content

            asst_msg: dict[str, Any] = {"role": "assistant", "content": content}
            for extra_k in ("reasoning_content", "reasoning", "refusal"):
                if extra_k in resp and resp[extra_k] is not None:
                    asst_msg[extra_k] = resp[extra_k]
            if tcalls:
                asst_msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["raw_arguments"] if "raw_arguments" in tc else json.dumps(tc.get("arguments") or {}, ensure_ascii=False)}}
                    for tc in tcalls
                ]
            self._append_msg(seat_id, asst_msg)
            messages.append(asst_msg)

            if not tcalls:
                if _deliver_pending():
                    continue
                # True async job / background-subagent wakeup: sleep with ZERO LLM calls until work finishes or PI writes!
                # Default `idle_wait_seconds=None` = NEVER time out long-running GPU jobs (zero artificial caps!).
                if not blind and seat_id == "lead" and wait_for_jobs and self._has_in_flight_work():
                    deadline = (time.monotonic() + float(idle_wait_seconds)) if idle_wait_seconds is not None else None
                    woke = False
                    while deadline is None or time.monotonic() < deadline:
                        time.sleep(min(float(poll_interval_seconds), 0.5))
                        if _deliver_pending():
                            woke = True
                            break
                        if not self._has_in_flight_work():
                            woke = _deliver_pending()
                            break
                    if woke:
                        continue
                break

            sealed_final = False
            batch_images: list[tuple[str, dict[str, Any]]] = []
            for tc in tcalls:
                tname = str(tc["name"])
                if sealed_final:
                    # Stop executing trailing tool calls in the same batch after a final milestone is sealed!
                    skip_res = {"skipped": True, "reason": "final_milestone_already_sealed"}
                    tmsg = {"role": "tool", "tool_call_id": str(tc["id"]), "name": tname, "content": strict_json_dumps(skip_res)}
                    self._append_msg(seat_id, tmsg)
                    messages.append(tmsg)
                    continue
                if tc.get("parse_error"):
                    tresult: dict[str, Any] = {"error": f"ArgumentParseError: {tc['parse_error']}. Please retry with valid JSON object arguments."}
                    ok = False
                else:
                    targs = dict(tc["arguments"]) if isinstance(tc.get("arguments"), Mapping) else {}
                    if tname == "gx_run" and not targs.get("op_id"):
                        targs["op_id"] = f"tc:{seat_id}:{tc['id']}"
                    try:
                        tresult = self.session.dispatch(tname, targs, seat_id=seat_id, issue=self.issue, opened_event_id=bound_oeid)
                        ok = True
                    except Exception as exc:
                        tresult = {"error": f"{type(exc).__name__}: {exc}"}
                        ok = False
                # Deliver _mcp_image after tool batch via standard OpenAI multimodal user message (never breaks tool-call ordering!)
                if isinstance(tresult, dict) and "_mcp_image" in tresult:
                    img_blk = tresult.get("_mcp_image")
                    if isinstance(img_blk, Mapping) and img_blk.get("data") and img_blk.get("mimeType"):
                        batch_images.append((str(tresult.get("preview") or tname), dict(img_blk)))
                    tresult = {k: v for k, v in tresult.items() if k != "_mcp_image"}
                wire_res = compact_publish_receipt(tresult) if (tname == "gx_publish" and ok and isinstance(tresult, Mapping)) else tresult
                tool_calls_count += 1
                tmsg = {"role": "tool", "tool_call_id": str(tc["id"]), "name": tname, "content": strict_json_dumps(wire_res)}
                self._append_msg(seat_id, tmsg)
                messages.append(tmsg)
                if tname == "gx_publish" and ok and tresult.get("sealed") and tresult.get("final"):
                    sealed_final = True
            if batch_images and not sealed_final:
                content_parts: list[dict[str, Any]] = []
                for label, ib in batch_images:
                    content_parts.append({"type": "text", "text": f"[Visual inspection image]: {label}"})
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:{ib['mimeType']};base64,{ib['data']}"}})
                img_msg = {"role": "user", "content": content_parts}
                self._append_msg(seat_id, img_msg)
                messages.append(img_msg)
            if sealed_final:
                break

        return {
            "seat_id": seat_id, "run_id": self.session.run_id, "run_status": self.session.store.get_run(self.session.run_id)["status"],
            "turns": turn, "final_message": last_content, "tool_calls_count": tool_calls_count,
            "board": fold_with_provenance(self.session.store, self.session.artifacts, self.session.run_id) if not blind else None,
        }
