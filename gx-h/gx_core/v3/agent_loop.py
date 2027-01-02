"""Autonomous Research AgentLoop for GX v3 (OpenAI/Kimi/DeepSeek over Clash + durable SQLite resume)."""
from __future__ import annotations

import json, os, threading, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store, strict_json_dumps, strict_json_loads
from .catalog import build_ambient_station_snapshot, v3_limits_provider
from .evidence import compact_publish_receipt, fold_with_provenance, scan_all_events
from .session import CLASH_HTTP_PROXY, ResearchSession, sync_steer_inbox

SYSTEM_PROMPT_LEAD = (
    "Use native shell and editing freely; GX tools are optional. "
    "Test rival hypotheses, check data/units/denominators directly, preserve cross-model disagreements, and never fabricate results. "
    "Optional gx_delegate(base='.') forks a CoW branch; blind=True seats run in a CPU-only offline sandbox."
)

SYSTEM_PROMPT_BLIND = (
    "You are an independent BLIND reviewer seat running in a physically isolated offline sandbox. "
    "Inspect ONLY the files in $GX_BLIND_BUNDLE using gx_exec, write any outputs to $GX_BLIND_OUT, "
    "and send your honest, unvarnished evaluation back to 'lead' via gx_send."
)


class OpenAICompatibleLLM:
    """Pure-stdlib Chat Completions tool-calling client strictly routed through Clash proxy."""

    def __init__(self, *, model: str, api_key: str | None = None, base_url: str | None = None, effort: str | None = None, timeout_seconds: float = 180.0) -> None:
        self.model = model
        self.api_key = api_key or os.environ.get("GX_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("KIMI_API_KEY") or ""
        self.base_url = (base_url or os.environ.get("GX_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.effort = str(effort).strip() if effort else None
        self.timeout_seconds = float(timeout_seconds)

    def __call__(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, seat_id: str) -> dict[str, Any]:
        url = self.base_url if self.base_url.endswith("/chat/completions") else f"{self.base_url}/chat/completions"
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        http_p = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or CLASH_HTTP_PROXY
        https_p = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or http_p
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({} if host in ("localhost", "127.0.0.1", "::1") else {"http": http_p, "https": https_p}))
        body: dict[str, Any] = {
            "model": self.model, "messages": messages, "tool_choice": "auto",
            "tools": [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t["inputSchema"]}} for t in tools],
        }
        if self.effort:
            body["reasoning_effort"] = self.effort
        headers = {"Content-Type": "application/json", "Accept": "application/json", **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})}
        try:
            req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
            with opener.open(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore").lower()
            except Exception:
                err_body = ""
            if exc.code == 400 and "reasoning_effort" in body and (not err_body or any(k in err_body for k in ("reasoning", "effort", "unknown", "unsupported", "unrecognized", "extra"))):
                body.pop("reasoning_effort", None)
                req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
                with opener.open(req, timeout=self.timeout_seconds) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            else:
                raise
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else None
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
            tcalls.append({"id": str(tc.get("id") or f"tc_{len(tcalls)}"), "name": str(fn.get("name") or ""), "arguments": parsed_args, **({"raw_arguments": raw_args} if isinstance(raw_args, str) else {}), **({"parse_error": parse_error} if parse_error else {})})
        return {
            "content": str(msg.get("content") or ""), "tool_calls": tcalls,
            **({"usage": dict(usage)} if usage else {}),
            **{k: msg[k] for k in ("reasoning_content", "reasoning", "refusal") if k in msg and msg[k] is not None},
        }


class ResearchAgentLoop:
    """Turn-by-turn durable autonomous scientific brain loop with real child subagent execution & crash resume."""

    def __init__(self, session: ResearchSession, llm: Callable[..., dict[str, Any]] | Any, *, issue: str = "default", system_prompt: str | None = None, register_child_runner: bool = True) -> None:
        self.session, self.llm, self.issue, self.system_prompt = session, llm, issue, system_prompt or SYSTEM_PROMPT_LEAD
        if register_child_runner:
            def _child_dispatch(sid: str, q: str, inf: dict[str, Any]) -> dict[str, Any]:
                return self._run_child_seat(sid, q, inf)
            if isinstance(llm, OpenAICompatibleLLM):
                _child_dispatch._binds_gpu_lease = True  # type: ignore[attr-defined]
            self.session.set_child_runner(_child_dispatch)

    def _call_llm(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], seat_id: str) -> dict[str, Any]:
        try:
            return self.llm(messages, tools, seat_id=seat_id)
        except TypeError:
            return self.llm(messages, tools)

    def _reconstruct_messages(self, seat_id: str, initial_prompt: str, *, blind: bool) -> tuple[list[dict[str, Any]], set[int]]:
        sys_msg = SYSTEM_PROMPT_BLIND if blind else self.system_prompt
        if not blind and seat_id == "lead":
            sys_msg = f"{sys_msg}\n\n{build_ambient_station_snapshot(self.session.catalog, gpu_allocator=self.session.engine.gpu_allocator, task=initial_prompt, run_id=self.session.run_id)}"
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_msg}]
        seat = self.session._seat(seat_id)
        min_eid = 0 if (seat_id == "lead" or seat.get("session_mode") == "resume") else int(seat.get("opened_event_id") or 0)
        turns = [ev for ev in scan_all_events(self.session.store, self.session.run_id) if ev["kind"] == "agent.message" and ev["payload"].get("seat_id") == seat_id and int(ev["event_id"]) >= min_eid]
        delivered_ids: set[int] = set()
        if turns:
            for ev in turns:
                messages.append(dict(ev["payload"]["message"]))
                delivered_ids.update(int(deid) for deid in (ev["payload"].get("delivered_event_ids") or ()))
            self._ack_delivered_outbox(seat_id, delivered_ids)
            self._repair_dangling_tool_calls(seat_id, messages, blind=blind)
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
        asst_idx, seen_reply_ids = None, set()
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
            tname, raw_a = str(fn.get("name") or ""), fn.get("arguments")
            try:
                parsed_a = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (dict(raw_a) if isinstance(raw_a, Mapping) else {})
            except Exception:
                parsed_a = {}
            tc_op = str(parsed_a.get("op_id") or f"tc:{seat_id}:{tcid}")
            recovered: dict[str, Any] = {"status": "not_executed_before_interruption", "tool": tname}
            if not blind and tname == "gx_run":
                row = self.session.store.conn.execute("SELECT job_id, status, completion_ref FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.session.run_id, tc_op)).fetchone()
                if row is not None:
                    recovered.update({"status": "recovered_after_interruption", "job_id": row["job_id"], "job_status": row["status"]})
                    if row["completion_ref"]:
                        comp = self.session.artifacts.read_json(str(row["completion_ref"]), run_id=self.session.run_id)
                        recovered.update({"completion_ref": row["completion_ref"], "scientific_verdict": comp.get("scientific_verdict"), "outputs": {k: v.get("artifact_ref") for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)}})
                elif (idem_row := self.session.store.conn.execute("SELECT response_json FROM idempotency WHERE run_id=? AND op_id=? AND response_json IS NOT NULL LIMIT 1", (self.session.run_id, tc_op)).fetchone()) is not None:
                    try:
                        saved = strict_json_loads(idem_row["response_json"], require_object=True)
                        outs_s = saved.get("outputs") if isinstance(saved.get("outputs"), Mapping) else {}
                        chk_e = [{"origin_run": self.session.run_id, "ref": str(r)} for r in outs_s.values() if r] + ([{"origin_run": self.session.run_id, "ref": str(saved["artifact_ref"])}] if saved.get("artifact_ref") else [])
                        if chk_e:
                            from .evidence import resolve_validity
                            blob_ok = all(self._verify_blob_ok(str(ce["ref"])) for ce in chk_e)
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

    def _verify_blob_ok(self, ref: str) -> bool:
        try:
            self.session.artifacts.verify(ref, run_id=self.session.run_id)
            return True
        except Exception:
            return False

    def _append_msg(self, seat_id: str, message: dict[str, Any], *, delivered_event_ids: Sequence[int] = ()) -> int:
        payload: dict[str, Any] = {"seat_id": seat_id, "message": message}
        if delivered_event_ids:
            payload["delivered_event_ids"] = [int(x) for x in delivered_event_ids]
        with self.session.store.tx():
            return self.session.store.append(self.session.run_id, "agent.message", seat_id, payload)

    def _drain_inbox_and_jobs(self, seat_id: str, delivered_ids: set[int], *, blind: bool) -> tuple[list[str], list[int]]:
        """Collect ALL undelivered PI/peer/child messages & completed jobs (NEVER skips mid-turn events!)."""
        min_eid = int(self.session._seat(seat_id).get("opened_event_id") or 0) if seat_id != "lead" else 0
        notes, new_eids = [], []
        if not blind:
            try:
                self.session._reconcile_and_pump()
            except Exception:
                pass
        for ev in scan_all_events(self.session.store, self.session.run_id):
            eid = int(ev["event_id"])
            if eid < min_eid or eid in delivered_ids:
                continue
            k, p = ev["kind"], ev["payload"]
            if k == "message.sent" and p.get("from") != seat_id and (p.get("to") == seat_id or (not blind and p.get("to") == "all")):
                if self.session.is_stale_sender_message(p):
                    continue
                sub_str = f" submissions={p['submissions']}" if p.get("submissions") else ""
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []}{sub_str})")
                new_eids.append(eid)
            elif not blind and k == "job.terminal" and seat_id == "lead":
                if str(p.get("job_id") or "") not in self.session._sync_exec_jobs:
                    notes.append(self.session.format_job_notification(p))
                new_eids.append(eid)
            elif k == "subagent.completed" and p.get("parent") == seat_id:
                tail = str(p.get("output_tail") or p.get("error") or p.get("stderr_tail") or "")[-500:]
                notes.append(f"[Subagent finished]: seat_id={p.get('seat_id')} status={p.get('status')} rc={p.get('returncode')} tail={tail}")
                new_eids.append(eid)
        return notes, new_eids

    def _ack_delivered_outbox(self, seat_id: str, delivered_eids: set[int]) -> None:
        if not delivered_eids:
            return
        acked_any = False
        for ob in self.session.store.pending_outbox(self.session.run_id):
            if int(ob["event_id"]) in delivered_eids or (ob["kind"] in ("subagent.spawned", "module.opened") and (ob.get("payload") or {}).get("seat_id") == seat_id):
                self.session.store.ack(str(ob["idempotency_key"]))
                acked_any = True
        if acked_any and seat_id == "lead":
            try:
                sync_steer_inbox(self.session.work_dir, self.session.store, self.session.run_id)
            except Exception:
                pass

    def _has_in_flight_work(self) -> bool:
        return self.session.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING') LIMIT 1", (self.session.run_id,)).fetchone() is not None or bool(self.session.active_background_children())

    def _run_child_seat(self, child_seat_id: str, question: str, info: dict[str, Any]) -> dict[str, Any]:
        blind, refs = bool(info.get("blind", False)), list(info.get("refs") or ())
        prompt = f"Blind review question: {question}\nBundle dir: {info['sandbox']['bundle_dir']}\nFiles: {info['sandbox']['bundle_files']}" if (blind and info.get("sandbox")) else (f"Delegated task: {question}\nAttached artifact refs: {refs}" if refs else question)
        child_llm, req_model = self.llm, info.get("model")
        route: dict[str, Any] | None = None
        if req_model:
            from .mcp_server import make_codex_child_runner, resolve_model_route
            def_m = self.llm.model if isinstance(self.llm, OpenAICompatibleLLM) else None
            def_bk = "api" if isinstance(self.llm, OpenAICompatibleLLM) else "codex"
            route = resolve_model_route(str(req_model), info.get("effort"), default_model=def_m, default_effort="high", default_backend=def_bk)
            if route["backend"] == "codex":
                runner = make_codex_child_runner(
                    workspace=self.session.store.path.parent,
                    run_id=self.session.run_id,
                    model=str(route["model"]),
                    effort=str(route["effort"]),
                    work_dir=self.session.work_dir,
                )
                return runner(child_seat_id, question, {**info, "background": False})
            if isinstance(self.llm, OpenAICompatibleLLM):
                api_k = os.environ.get(str(route.get("api_key_env") or "")) if route.get("api_key_env") else self.llm.api_key
                child_llm = OpenAICompatibleLLM(model=str(route["model"]), api_key=api_k, base_url=route.get("base_url") or self.llm.base_url, effort=route.get("effort"))
            else:
                api_k = os.environ.get(str(route.get("api_key_env") or "")) if route.get("api_key_env") else None
                child_llm = OpenAICompatibleLLM(model=str(route["model"]), api_key=api_k, base_url=route.get("base_url"), effort=route.get("effort"))
        target_wd = Path(str(info["work_dir"])) if (not blind and info.get("work_dir")) else self.session.work_dir
        if info.get("gpu_uuids") and not blind and isinstance(child_llm, OpenAICompatibleLLM):
            from .mcp_server import _infer_provider_defaults, _run_api_child_isolated, build_codex_env
            hroot = Path(__file__).resolve().parents[2]
            _def_u, def_k = _infer_provider_defaults(child_llm.model)
            eff_route = {
                "backend": "api",
                "model": child_llm.model,
                "effort": str((route or {}).get("effort") or info.get("effort") or "high"),
                "base_url": (route or {}).get("base_url") or child_llm.base_url,
                "api_key_env": (route or {}).get("api_key_env") or def_k,
            }
            spec_doc = {
                "workspace": str(self.session.store.path.parent.resolve()),
                "run_id": self.session.run_id,
                "seat_id": child_seat_id,
                "prompt": prompt,
                "work_dir": str(target_wd.resolve()),
                "blind": False,
                "route": eff_route,
                "opened_event_id": info.get("event_id"),
                **({"gpu_lease": info["gpu_lease"]} if info.get("gpu_lease") else {}),
            }
            return _run_api_child_isolated(
                spec_doc=spec_doc,
                env=build_codex_env(extra={"CUDA_VISIBLE_DEVICES": str(info["gpu_uuids"])}),
                py_path=f"{hroot.parent}:{hroot}",
                cwd=target_wd,
            )
        if (info.get("background") and threading.current_thread() is not threading.main_thread()) or (target_wd != self.session.work_dir):
            bg_store = open_store(self.session.store.path)
            try:
                bg_arts, bg_bud = ArtifactStore(bg_store, self.session.artifacts.root), BudgetLedger(bg_store)
                bg_gpu = GpuAllocator(self.session.engine.gpu_allocator.path) if self.session.engine.gpu_allocator is not None else None
                bg_eng = ComputeEngine(bg_store, bg_arts, bg_bud, self.session.engine.jobs_root, verifier_registry=self.session.engine.verifier_registry, gpu_allocator=bg_gpu, limits_provider=v3_limits_provider)
                bg_sess = ResearchSession(bg_store, bg_arts, bg_bud, bg_eng, run_id=self.session.run_id, work_dir=target_wd, budget_ref=self.session.budget_ref, catalog=None, blind_root=self.session._blind_root, fetch_transport=self.session._fetch_transport, unshare_bin=self.session._unshare_bin)
                try:
                    return ResearchAgentLoop(bg_sess, child_llm, issue=self.issue, system_prompt=self.system_prompt, register_child_runner=False).run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)
                finally:
                    bg_sess.close()
            finally:
                bg_store.close()
        if child_llm is not self.llm:
            return ResearchAgentLoop(self.session, child_llm, issue=self.issue, system_prompt=self.system_prompt, register_child_runner=False).run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)
        return self.run(prompt, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)

    def cancel_active_jobs(self, *, reason: str = "pi_urgent_cancel") -> dict[str, Any]:
        cancelled, failed = [], []
        for r in self.session.store.conn.execute("SELECT job_id FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING')", (self.session.run_id,)).fetchall():
            jid = str(r["job_id"])
            try:
                cancelled.append({"job_id": jid, "status": self.session.engine.cancel(jid, owner="host", reason=reason)["status"]})
            except Exception as exc:
                failed.append({"job_id": jid, "error": f"{type(exc).__name__}: {exc}"})
        return {"cancelled_jobs": cancelled, "failed_cancels": failed}

    def send_pi_message(self, text: str, *, to: str = "lead", refs: Sequence[str] = (), cancel_jobs: bool = False) -> int:
        with self.session.store.tx():
            eid = self.session.store.append(self.session.run_id, "message.sent", "pi", {"issue": self.issue, "from": "pi", "to": to, "text": text, "refs": list(refs), **({"cancel_jobs": True} if cancel_jobs else {})})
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

        turn, last_content, tool_calls_count = 0, "", 0
        usage_totals: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        while max_turns is None or turn < max_turns:
            turn += 1
            _deliver_pending()
            resp = self._call_llm(messages, tools, seat_id)
            if isinstance(resp.get("usage"), Mapping):
                for uk in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if isinstance(resp["usage"].get(uk), (int, float)):
                        usage_totals[uk] += int(resp["usage"][uk])
            content, tcalls = str(resp.get("content") or ""), list(resp.get("tool_calls") or ())
            last_content = content
            asst_msg: dict[str, Any] = {"role": "assistant", "content": content, **{k: resp[k] for k in ("reasoning_content", "reasoning", "refusal") if k in resp and resp[k] is not None}}
            if tcalls:
                asst_msg["tool_calls"] = [{"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["raw_arguments"] if "raw_arguments" in tc else json.dumps(tc.get("arguments") or {}, ensure_ascii=False)}} for tc in tcalls]
            self._append_msg(seat_id, asst_msg)
            messages.append(asst_msg)
            if not tcalls:
                if _deliver_pending():
                    continue
                if not blind and seat_id == "lead" and wait_for_jobs and self._has_in_flight_work():
                    deadline, woke = ((time.monotonic() + float(idle_wait_seconds)) if idle_wait_seconds is not None else None), False
                    cur_sleep = max(0.05, min(float(poll_interval_seconds), 0.5))
                    while deadline is None or time.monotonic() < deadline:
                        rem = (deadline - time.monotonic()) if deadline is not None else cur_sleep
                        time.sleep(min(cur_sleep, max(0.01, rem)))
                        if _deliver_pending():
                            woke = True
                            break
                        if not self._has_in_flight_work():
                            woke = _deliver_pending()
                            break
                        cur_sleep = min(cur_sleep * 1.5, 5.0)
                    if woke:
                        continue
                break
            sealed_final, batch_images = False, []
            for tc in tcalls:
                tname = str(tc["name"])
                if sealed_final:
                    tmsg = {"role": "tool", "tool_call_id": str(tc["id"]), "name": tname, "content": strict_json_dumps({"skipped": True, "reason": "final_milestone_already_sealed"})}
                    self._append_msg(seat_id, tmsg)
                    messages.append(tmsg)
                    continue
                if tc.get("parse_error"):
                    tresult, ok = {"error": f"ArgumentParseError: {tc['parse_error']}. Please retry with valid JSON object arguments."}, False
                else:
                    targs = dict(tc["arguments"]) if isinstance(tc.get("arguments"), Mapping) else {}
                    if tname == "gx_run" and not targs.get("op_id"):
                        targs["op_id"] = f"tc:{seat_id}:{tc['id']}"
                    try:
                        tresult, ok = self.session.dispatch(tname, targs, seat_id=seat_id, issue=self.issue, opened_event_id=bound_oeid), True
                    except Exception as exc:
                        tresult, ok = {"error": f"{type(exc).__name__}: {exc}"}, False
                if isinstance(tresult, dict) and "_mcp_image" in tresult:
                    if isinstance(img_blk := tresult.get("_mcp_image"), Mapping) and img_blk.get("data") and img_blk.get("mimeType"):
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
                img_msg = {"role": "user", "content": [p for label, ib in batch_images for p in ({"type": "text", "text": f"[Visual inspection image]: {label}"}, {"type": "image_url", "image_url": {"url": f"data:{ib['mimeType']};base64,{ib['data']}"}})]}
                self._append_msg(seat_id, img_msg)
                messages.append(img_msg)
            if sealed_final:
                break

        return {
            "seat_id": seat_id, "run_id": self.session.run_id, "run_status": self.session.store.get_run(self.session.run_id)["status"],
            "turns": turn, "final_message": last_content, "tool_calls_count": tool_calls_count,
            **({"usage": usage_totals, "tokens_used": usage_totals["total_tokens"]} if usage_totals["total_tokens"] > 0 else {}),
            "board": fold_with_provenance(self.session.store, self.session.artifacts, self.session.run_id) if not blind else None,
        }
