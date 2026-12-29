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
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

from ..v2.store import strict_json_dumps
from .evidence import fold, scan_all_events
from .session import CLASH_HTTP_PROXY, ResearchSession

SYSTEM_PROMPT_LEAD = (
    "You are an autonomous Principal Investigator / Scientific Lead running inside GX v3. "
    "You have complete freedom to inspect files, fetch literature/data, write and run Python scripts "
    "(gx_exec and gx_run('./script.py')), run installed scientific tools (gx_find -> gx_run), "
    "delegate subagents (including blind=true independent reviewers), maintain competing hypotheses "
    "(gx_send to='board'), and publish transparent evidence-backed milestones (gx_publish). "
    "Think like a rigorous scientist: test rival hypotheses, check data/units/denominators directly, "
    "preserve cross-model disagreements, and never fabricate results."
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
            proxy = os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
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
            raw_args = fn.get("arguments")
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (dict(raw_args) if isinstance(raw_args, Mapping) else {})
            tcalls.append({"id": str(tc.get("id") or f"tc_{len(tcalls)}"), "name": str(fn.get("name") or ""), "arguments": parsed_args})
        return {"content": str(msg.get("content") or ""), "tool_calls": tcalls}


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

    def _reconstruct_messages(self, seat_id: str, initial_prompt: str, *, blind: bool) -> tuple[list[dict[str, Any]], int]:
        """Reconstruct exact conversation history from durable SQLite events for crash-safe resume."""
        sys_msg = SYSTEM_PROMPT_BLIND if blind else self.system_prompt
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_msg}]
        turns = [
            ev for ev in scan_all_events(self.session.store, self.session.run_id)
            if ev["kind"] == "agent.message" and ev["payload"].get("seat_id") == seat_id
        ]
        if turns:
            for ev in turns:
                messages.append(dict(ev["payload"]["message"]))
            return messages, int(turns[-1]["event_id"])
        user_msg = {"role": "user", "content": initial_prompt}
        with self.session.store.tx():
            eid = self.session.store.append(self.session.store.get_run(self.session.run_id)["run_id"], "agent.message", seat_id, {"seat_id": seat_id, "message": user_msg})
        messages.append(user_msg)
        return messages, eid

    def _append_msg(self, seat_id: str, message: dict[str, Any]) -> int:
        with self.session.store.tx():
            return self.session.store.append(self.session.run_id, "agent.message", seat_id, {"seat_id": seat_id, "message": message})

    def _drain_inbox_and_jobs(self, seat_id: str, after_event_id: int, *, blind: bool) -> tuple[list[str], int]:
        """Collect newly arrived PI/peer messages and completed async jobs since `after_event_id`."""
        if not blind:
            try:
                self.session.engine.reconcile(run_id=self.session.run_id)
            except Exception:
                pass
        notes: list[str] = []
        cursor = after_event_id
        for ev in scan_all_events(self.session.store, self.session.run_id, after_event_id=after_event_id):
            eid = int(ev["event_id"])
            if eid > cursor:
                cursor = eid
            k, p = ev["kind"], ev["payload"]
            if k == "message.sent" and p.get("to") in (seat_id, "all") and p.get("from") != seat_id:
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []})")
            elif not blind and k == "job.terminal" and seat_id == "lead":
                notes.append(f"[Job finished]: job_id={p.get('job_id')} status={p.get('status')} verdict={p.get('scientific_verdict')}")
        # Acknowledge pending outbox entries targeted at this seat
        for ob in self.session.store.pending_outbox(self.session.run_id):
            op = ob.get("payload") or {}
            if op.get("to") == seat_id or op.get("seat_id") == seat_id:
                self.session.store.ack(str(ob["idempotency_key"]))
        return notes, cursor

    def _run_child_seat(self, child_seat_id: str, question: str, info: dict[str, Any]) -> dict[str, Any]:
        blind = bool(info.get("blind", False))
        prompt = question
        if blind and info.get("sandbox"):
            prompt = f"Blind review question: {question}\nBundle dir: {info['sandbox']['bundle_dir']}\nFiles: {info['sandbox']['bundle_files']}"
        return self.run(prompt, seat_id=child_seat_id, max_turns=25)

    def send_pi_message(self, text: str, *, to: str = "lead", refs: Sequence[str] = ()) -> int:
        """Allow PI to steer or inject new data mid-run at any time."""
        with self.session.store.tx():
            eid = self.session.store.append(
                self.session.run_id, "message.sent", "pi",
                {"issue": self.issue, "from": "pi", "to": to, "text": text, "refs": list(refs)},
            )
            self.session.store.enqueue_outbox(f"pi:{self.session.run_id}:{to}:{eid}", eid)
        return eid

    def run(self, prompt: str, *, seat_id: str = "lead", max_turns: int | None = None) -> dict[str, Any]:
        """Run autonomous scientific turns until completion (default `max_turns=None` = zero task limit!)."""
        seat = self.session._seat(seat_id)
        blind = bool(seat["blind"])
        tools = self.session.tool_schemas(seat_id=seat_id)
        messages, cursor = self._reconstruct_messages(seat_id, prompt, blind=blind)

        turn = 0
        last_content = ""
        tool_events: list[dict[str, Any]] = []
        while max_turns is None or turn < max_turns:
            turn += 1
            notes, cursor = self._drain_inbox_and_jobs(seat_id, cursor, blind=blind)
            if notes:
                note_msg = {"role": "user", "content": "\n".join(notes)}
                self._append_msg(seat_id, note_msg)
                messages.append(note_msg)

            resp = self._call_llm(messages, tools, seat_id)
            content = str(resp.get("content") or "")
            tcalls = list(resp.get("tool_calls") or ())
            last_content = content

            asst_msg: dict[str, Any] = {"role": "assistant", "content": content}
            if tcalls:
                asst_msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False)}}
                    for tc in tcalls
                ]
            cursor = self._append_msg(seat_id, asst_msg)
            messages.append(asst_msg)

            if not tcalls:
                # Check if any newly arrived inbox/job notifications owe another turn
                late_notes, cursor = self._drain_inbox_and_jobs(seat_id, cursor, blind=blind)
                if late_notes:
                    nm = {"role": "user", "content": "\n".join(late_notes)}
                    cursor = self._append_msg(seat_id, nm)
                    messages.append(nm)
                    continue
                break

            sealed_final = False
            for tc in tcalls:
                tname = str(tc["name"])
                targs = tc.get("arguments") if isinstance(tc.get("arguments"), Mapping) else {}
                try:
                    tresult = self.session.dispatch(tname, targs, seat_id=seat_id, issue=self.issue)
                    ok = True
                except Exception as exc:
                    tresult = {"error": f"{type(exc).__name__}: {exc}"}
                    ok = False
                tool_events.append({"turn": turn, "tool": tname, "ok": ok, "result": tresult})
                tmsg = {"role": "tool", "tool_call_id": str(tc["id"]), "name": tname, "content": strict_json_dumps(tresult)}
                cursor = self._append_msg(seat_id, tmsg)
                messages.append(tmsg)
                if tname == "gx_publish" and ok and tresult.get("sealed") and tresult.get("final"):
                    sealed_final = True
            if sealed_final:
                break

        run_row = self.session.store.get_run(self.session.run_id)
        return {
            "seat_id": seat_id,
            "run_id": self.session.run_id,
            "run_status": run_row["status"],
            "turns": turn,
            "final_message": last_content,
            "tool_calls_count": len(tool_events),
            "board": fold(scan_all_events(self.session.store, self.session.run_id), primary_run_id=self.session.run_id) if not blind else None,
        }
