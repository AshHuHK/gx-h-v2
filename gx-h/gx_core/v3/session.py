"""Codex-Native Autonomous Research Session for GX v3 (zero p0, zero bio imports)."""
from __future__ import annotations

import fcntl, fnmatch, hashlib, json, os, re, shutil, signal, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request, uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from ..errors import IdempotencyConflict, ResourceDenied, SchemaInvalid, ScopeDenied
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.store import Store, canonical_sha256, open_store, strict_json_dumps, strict_json_loads
from .blind import BlindSandbox, _ensure_py_shim_dir
from .catalog import (
    MethodSpec, UnifiedCatalog, WS_MAX_ENTRIES, WS_MAX_FILE_BYTES, WS_MAX_TOTAL_BYTES,
    bio_library_paths, discover_databases, discover_optional_skills,
    domain_media_types, domain_uri_shorthands, parse_seeds, read_database, read_optional_skill,
    resolve_default_science_python, validate_or_infer_upstream_output_name,
)
from .evidence import (
    _verify_local_producer_job, build_run_provenance, fold_with_provenance,
    has_concurrent_retraction, is_partial_output_file, is_partial_outputs, normalize_relation,
    publish_milestone, resolve_validity, scan_all_events, summarize_board, validate_item_cache_origins,
    verify_external_origin_live,
)
from .materials import preview_material

CLASH_HTTP_PROXY = "http://127.0.0.1:7890"
CLASH_SOCKS_PROXY = "socks5h://127.0.0.1:7891"
MAX_TOOL_SCHEMA_BYTES = 6144
MCP_SAFE_WAIT_SLICE_SECONDS = 150.0
EXEC_AUTO_SEAL_MAX_BYTES = 64 * 1024 * 1024
_CPU_LAUNCH_LOCK = threading.Lock()


def station_memory_dir(station_home: Path | str | None = None) -> Path | None:
    raw = str(station_home) if station_home is not None else os.environ.get("GX_STATION_HOME")
    return (Path(raw).expanduser().resolve() / "station_memory") if raw and str(raw).strip() else None

_EDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"role": {"type": "string"}, "ref": {"type": "string"}, "path": {"type": "string"}, "output": {"type": "string"}},
    "required": ["role"],
}


_MEDIA_BY_EXT: dict[str, str] = {
    ".json": "application/json", ".csv": "text/csv", ".tsv": "text/plain",
    ".txt": "text/plain", ".md": "text/plain", ".py": "text/plain",
    ".yaml": "text/plain", ".yml": "text/plain",
}
_TRANSIENT_QUEUE_RULES: frozenset[str] = frozenset({
    "gpu_slots_full", "gpu_declared_vram_exceeded", "gpu_free_vram_insufficient", "gpu_exclusive_conflict",
})
_VOLATILE_ENV_KEYS: frozenset[str] = frozenset({
    "GX_STATION_HOME", "GX_AUTO_REUSE", "GX_ITEM_CACHE",
    "GX_SOURCE_DB", "GX_SOURCE_RUN", "GX_SOURCE_JOB",
    "GX_GPU_LOCK_DB", "GX_HOT_WEIGHTS", "GX_HOT_WEIGHTS_SOCKET",
    "GX_HOT_WEIGHTS_GPU_UUID",
})
_LOCAL_EXEC_PROCS: dict[str, subprocess.Popen[Any]] = {}
_ACTIVE_INLINE_EXECS: set[tuple[str, str]] = set()


def _stat_out_dir(out_dir: Path) -> dict[str, list[int]]:
    """Fast stat-only snapshot of work/out/ (zero hashing, zero workspace scan, zero file copies)."""
    snap: dict[str, list[int]] = {}
    if not out_dir.is_dir():
        return snap
    for p in out_dir.rglob("*"):
        if p.is_file() and not p.is_symlink() and not p.name.startswith(".gxtmp."):
            try:
                st = p.stat()
                snap[p.relative_to(out_dir).as_posix()] = [int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size)]
            except OSError:
                continue
    return snap


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while ch := fh.read(1 << 20):
            h.update(ch)
    return h.hexdigest()


def _norm_launch_env(env: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (env or {}).items() if k not in _VOLATILE_ENV_KEYS}


def _guess_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    return _MEDIA_BY_EXT.get(ext) or domain_media_types().get(ext) or "application/octet-stream"


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        s["required"] = required
    return s


RESIDENT_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "name": "gx_exec",
        "description": "Run local shell/Python in work_dir (auto-seals new work/out/*; supports gpus, bg, wait:<job_id>, cancel:<job_id>, apply:<cp_id>).",
        "inputSchema": _obj(
            {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_seconds": {"type": "number"},
                "inputs": {"type": "object"},
                "gpus": {"type": "integer"},
                "bg": {"type": "boolean"},
            },
            ["command"],
        ),
    },
    {
        "type": "function",
        "name": "gx_fetch",
        "description": "Download a URL through Clash proxy into immutable CAS and return its artifact ref.",
        "inputSchema": _obj({"url": {"type": "string"}, "output": {"type": "string"}}, ["url"]),
    },
    {
        "type": "function",
        "name": "gx_find",
        "description": "Inspect method cards (ref=<method_id>), artifacts, jobs, branches, board, memory, skills, databases, or PDF pages (query='render=page:N').",
        "inputSchema": _obj({"query": {"type": "string"}, "kind": {"type": "string"}, "ref": {"type": "string"}}),
    },
    {
        "type": "function",
        "name": "gx_run",
        "description": "Run a managed method or .py script (accepts local file paths or refs in inputs; outputs materialize to results/<job_id>/). Use method='wait' (params.job_ids/seat_ids, mode='any'|'all') or method='cancel' (params.job_id).",
        "inputSchema": _obj(
            {
                "method": {"type": "string"},
                "inputs": {"type": "array", "items": _EDGE_SCHEMA},
                "params": {"type": "object"},
                "ops": {"type": "object"},
                "op_id": {"type": "string"},
                "wait": {"type": "boolean", "default": True},
            },
            ["method"],
        ),
    },
    {
        "type": "function",
        "name": "gx_delegate",
        "description": "Delegate to a subagent or offline blind=True reviewer (optional model, effort, gpus, background, base='.' CoW branch, session='resume'|'fork:<seat>').",
        "inputSchema": _obj(
            {
                "question": {"type": "string"},
                "kind": {"type": "string", "enum": ["module", "subagent"], "default": "subagent"},
                "module_id": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "blind": {"type": "boolean", "default": False},
                "background": {"type": "boolean", "default": False},
                "base": {"type": "string"},
                "session": {"type": "string"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "gpus": {"type": "integer"},
            },
            ["question"],
        ),
    },
    {
        "type": "function",
        "name": "gx_send",
        "description": "Send message to seat/board, note hypothesis/observation, or retract stale evidence (retract_ref, retract_reason).",
        "inputSchema": _obj(
            {
                "to": {"type": "string"},
                "text": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "relation": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "prediction": {"type": "object"},
                "observation": {"type": "object"},
                "retract_ref": {"type": "string"},
                "retract_reason": {"type": "string"},
            },
            ["to", "text"],
        ),
    },
    {
        "type": "function",
        "name": "gx_publish",
        "description": "Seal a formal milestone/final report with R15 provenance checks (verdict, refs, claims, retractions).",
        "inputSchema": _obj(
            {
                "report": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "final": {"type": "boolean", "default": False},
                "verdict": {"type": "string", "enum": ["SUPPORTED", "REFUTED", "INCONCLUSIVE", "NEGATIVE", "EXPLORATORY"]},
                "claims": {"type": "array"},
                "retractions": {"type": "array"},
                "require_verified": {"type": "boolean", "default": False},
            },
            ["report"],
        ),
    },
)


def sync_steer_inbox(work_dir: Path, store: Store, run_id: str, *, target_seat: str = "lead") -> list[dict[str, Any]]:
    """Rebuildable projection of unacked PI steering messages targeting `target_seat` (or 'all') from SQLite outbox."""
    pending: list[dict[str, Any]] = []
    for ob in store.pending_outbox(run_id):
        if ob.get("kind") == "message.sent":
            p = ob.get("payload") or {}
            to_s = str(p.get("to") or "lead")
            if str(p.get("from") or "").lower() == "pi" and to_s in (target_seat, "all"):
                pending.append({
                    "event_id": int(ob["event_id"]), "idempotency_key": str(ob["idempotency_key"]),
                    "to": to_s, "text": str(p.get("text") or ""),
                    "refs": list(p.get("refs") or ()), "cancel_jobs": bool(p.get("cancel_jobs", False)),
                })
    inbox_p = Path(work_dir) / ".gx_steer.inbox"
    if not pending:
        inbox_p.unlink(missing_ok=True)
        return []
    body = "\n".join(json.dumps(item, ensure_ascii=False) for item in pending) + "\n"
    if inbox_p.is_file():
        try:
            if inbox_p.read_text(encoding="utf-8") == body:
                return pending
        except OSError:
            pass
    inbox_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = inbox_p.parent / f".gx_steer_{uuid.uuid4().hex[:8]}.tmp"
    tmp_p.write_text(body, encoding="utf-8")
    os.replace(tmp_p, inbox_p)
    return pending


def resident_tool_schemas(*, blind: bool = False) -> list[dict[str, Any]]:
    """Return exact tool schemas (7 for lead/normal seats; 3 safe local tools for blind=True seats)."""
    if blind:
        allowed = {"gx_exec", "gx_find", "gx_send"}
        return json.loads(json.dumps([t for t in RESIDENT_TOOLS if t["name"] in allowed], ensure_ascii=False))
    raw = json.dumps(list(RESIDENT_TOOLS), ensure_ascii=False, separators=(",", ":"))
    assert len(raw.encode("utf-8")) <= MAX_TOOL_SCHEMA_BYTES
    return json.loads(raw)


class _ClashProxyEnforcer(urllib.request.BaseHandler):
    """Enforce mandatory Clash proxy for all non-loopback HTTP/HTTPS requests & redirects (ignores NO_PROXY)."""

    handler_order = 550  # Run AFTER AbstractHTTPHandler sets destination Host header (prevents Host: 127.0.0.1:7890!)

    def __init__(self, proxy_url: str) -> None:
        parsed = urllib.parse.urlsplit(proxy_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SchemaInvalid(f"invalid Clash proxy URL: {proxy_url!r}")
        if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise SchemaInvalid(f"refusing non-local proxy override: {proxy_url!r}")
        self._proxy_addr = parsed.netloc

    def _apply(self, req: urllib.request.Request) -> urllib.request.Request:
        parsed = urllib.parse.urlsplit(req.full_url)
        if (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            req.add_unredirected_header("Host", parsed.netloc)
            req.set_proxy(self._proxy_addr, parsed.scheme)
        return req

    http_request = _apply
    https_request = _apply


def _default_proxy_fetch(url: str) -> tuple[bytes, str]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SchemaInvalid(f"unsupported fetch url: {url!r}")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _ClashProxyEnforcer(CLASH_HTTP_PROXY),
    )
    req = urllib.request.Request(url, headers={"User-Agent": "GX-v3/1.0"})
    with opener.open(req, timeout=30.0) as resp:
        ctype = resp.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
        return resp.read(), ctype or "application/octet-stream"


def persist_subagent_completion(
    db_path: Path | str, run_id: str, *, seat_id: str, parent: str, issue: str, blind: bool,
    rc: int | None = None, out_tail: str = "", err_tail: str = "", err_msg: str | None = None,
    ok: bool | None = None, opened_event_id: int | None = None, tokens_used: int | None = None,
    codex_thread_id: str | None = None, exit_checkpoint: str | None = None,
    exit_checkpoint_path: str | None = None, changed_files: Sequence[str] | None = None,
    enqueue_outbox: bool = True,
) -> int:
    """Shared durable subagent.completed (+ optional outbox) writer used by sync, thread & detached child reapers."""
    eff_ok = ((err_msg is None) and (rc is None or rc == 0)) if ok is None else bool(ok)
    payload_c: dict[str, Any] = {
        "issue": str(issue or "default"), "seat_id": str(seat_id), "parent": str(parent or "lead"), "blind": bool(blind),
        "status": "OK" if eff_ok else "FAILED", "returncode": rc, "output_tail": str(out_tail or "")[-2000:],
        "stderr_tail": str(err_tail or "")[-1000:], "error": err_msg,
        **({"opened_event_id": int(opened_event_id)} if opened_event_id is not None else {}),
        **({"tokens_used": int(tokens_used)} if isinstance(tokens_used, int) and not isinstance(tokens_used, bool) else {}),
        **({"codex_thread_id": str(codex_thread_id)} if codex_thread_id else {}),
        **({"exit_checkpoint": str(exit_checkpoint), "exit_checkpoint_path": str(exit_checkpoint_path or "")} if exit_checkpoint else {}),
        **({"changed_files": list(changed_files)[:50]} if changed_files else {}),
    }
    with open_store(Path(db_path)) as bg_store:
        with bg_store.tx():
            if exit_checkpoint and exit_checkpoint_path:
                bg_store.append(str(run_id), "workspace.checkpoint", str(seat_id), {"checkpoint_id": str(exit_checkpoint), "path": str(exit_checkpoint_path), "seat_id": str(seat_id), "changed_files": list(changed_files or ())[:50]}, subject_id=str(exit_checkpoint))
            ceid = bg_store.append(str(run_id), "subagent.completed", str(seat_id), payload_c, subject_id=str(seat_id))
            if enqueue_outbox:
                bg_store.enqueue_outbox(f"subagent.completed:{run_id}:{seat_id}:{ceid}", ceid)
            return ceid


class ResearchSession:
    """Codex-native flexible autonomous research runtime built cleanly on sealed Stage 0."""

    def __init__(
        self, store: Store, artifacts: ArtifactStore, budgets: BudgetLedger, engine: ComputeEngine, *,
        run_id: str, work_dir: Path, budget_ref: str, catalog: UnifiedCatalog | None = None,
        load_installed_catalog: bool = True, blind_root: Path | None = None,
        fetch_transport: Callable[[str], tuple[bytes, str]] | None = None, unshare_bin: str | None = None,
        child_runner: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.store, self.artifacts, self.budgets, self.engine = store, artifacts, budgets, engine
        self.run_id, self.budget_ref = run_id, budget_ref
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        (self.work_dir / "out").mkdir(exist_ok=True)
        self.catalog = catalog or UnifiedCatalog(load_installed=load_installed_catalog, work_dir=self.work_dir)
        self._fetch_transport, self._blind_root, self._unshare_bin = fetch_transport or _default_proxy_fetch, blind_root, unshare_bin
        self._blind: BlindSandbox | None = None  # LAZY: initialized ONLY when blind=True is requested!
        self._has_detached_blind, self._child_runner = False, child_runner
        self._bg_threads: dict[str, threading.Thread] = {}
        self._fetch_suggested: set[tuple[str, ...]] = set()
        self._seats: dict[str, dict[str, Any]] = {"lead": {"seat_id": "lead", "kind": "root", "module_id": None, "blind": False, "parent": None}}
        self._modules: dict[str, dict[str, Any]] = {}
        self._published_cache_jobs: set[str] = set()
        self._materialized_jobs: set[str] = set()
        self._materialize_attempts: dict[str, int] = {}
        self._item_origin_jobs: set[tuple[str, str]] = set()
        self._reusable_job_ids: set[str] = set()
        self._sync_exec_jobs: set[str] = set()
        self._finalized_work_execs: set[str] = set()
        self._hydrated_event_id = 0
        self._sync_seats()

    def _get_blind_sandbox(self) -> BlindSandbox:
        if self._blind is None:
            ws_root = self.store.path.parent
            codex_sess = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).resolve() / "sessions"
            prot = [self.work_dir, self.artifacts.root, self.store.path, self.engine.jobs_root, ws_root / "workspaces", ws_root / "work_branches", codex_sess]
            st_raw = os.environ.get("GX_STATION_HOME")
            for extra_p in (Path(st_raw).expanduser().resolve() if st_raw else None, station_memory_dir(), self._global_cache_dir()):
                if extra_p is not None and extra_p not in prot:
                    prot.append(extra_p)
            self._blind = BlindSandbox(protected_paths=prot, blind_root=self._blind_root, unshare_bin=self._unshare_bin)
        return self._blind

    def _sync_seats(self) -> None:
        for ev in scan_all_events(self.store, self.run_id, after_event_id=self._hydrated_event_id):
            eid, k, p = int(ev["event_id"]), ev["kind"], ev["payload"]
            self._hydrated_event_id = max(self._hydrated_event_id, eid)
            if k == "subagent.completed":
                sid_c = str(p.get("seat_id") or ev.get("subject_id") or "")
                s_cur = self._seats.get(sid_c)
                if s_cur is not None:
                    cur_oe, p_oe = int(s_cur.get("opened_event_id") or 0), p.get("opened_event_id")
                    if p_oe is not None and cur_oe > 0 and int(p_oe) != cur_oe:
                        continue
                    s_cur["completed_event_id"] = eid
                    if p.get("codex_thread_id"):
                        s_cur["codex_thread_id"] = str(p["codex_thread_id"])
                    if p.get("exit_checkpoint"):
                        s_cur["exit_checkpoint"] = str(p["exit_checkpoint"])
                        s_cur["exit_checkpoint_path"] = p.get("exit_checkpoint_path")
                continue
            if k not in ("module.opened", "subagent.spawned"):
                continue
            sid = str(p.get("module_id" if k == "module.opened" else "seat_id") or "")
            if not sid:
                continue
            prev_s = self._seats.get(sid) or {}
            is_res = p.get("session_mode") == "resume"
            pmod = sid if k == "module.opened" else p.get("module_id")
            eff_blind = bool(p.get("blind") or (pmod and self._modules.get(str(pmod), {}).get("blind")))
            if k == "module.opened":
                self._modules[sid] = {"module_id": sid, "blind": eff_blind, "refs": list(p.get("refs") or ())}
            self._seats[sid] = {
                "seat_id": sid, "kind": "module" if k == "module.opened" else "subagent", "module_id": pmod,
                "blind": eff_blind, "parent": ev.get("actor") if k == "module.opened" else p.get("parent"),
                "allowed_refs": list(p.get("refs") or ()), "bundle_dir": p.get("bundle_dir"),
                "question": str(p.get("question") or ""), "opened_event_id": eid, "completed_event_id": None,
                "background": bool(p.get("background")), "bg_mode": p.get("bg_mode"), "owner_pid": p.get("owner_pid"),
                "work_dir": p.get("work_dir") or (prev_s.get("work_dir") if is_res else None),
                "base_checkpoint": p.get("base_checkpoint") or (prev_s.get("base_checkpoint") if is_res else None),
                "session_mode": p.get("session_mode"),
                "exit_checkpoint": prev_s.get("exit_checkpoint") if is_res else None,
                "exit_checkpoint_path": prev_s.get("exit_checkpoint_path") if is_res else None,
                "codex_thread_id": prev_s.get("codex_thread_id") if is_res else None,
            }

    def _ensure_blind_seat(self, seat: Mapping[str, Any]) -> dict[str, Any]:
        return self._get_blind_sandbox().ensure_provisioned(seat_id=str(seat["seat_id"]), run_id=self.run_id, artifacts=self.artifacts, refs=list(seat.get("allowed_refs") or ()), question=str(seat.get("question") or ""), bundle_dir=seat.get("bundle_dir"))

    def _seat(self, seat_id: str) -> dict[str, Any]:
        self._sync_seats()
        if (seat := self._seats.get(seat_id)) is None:
            raise ScopeDenied(f"unknown seat_id: {seat_id}")
        return seat

    def close(self) -> None:
        if self._blind is not None and not self._has_detached_blind:
            self._blind.cleanup()
        if getattr(self.engine, "gpu_allocator", None) is not None:
            try:
                self.engine.gpu_allocator.close()
            except Exception:
                pass

    def is_stale_sender_message(self, payload: Mapping[str, Any]) -> bool:
        snd, oe = str(payload.get("from") or ""), payload.get("opened_event_id")
        if not snd or snd == "lead" or oe is None:
            return False
        self._sync_seats()
        cur_oe = int((self._seats.get(snd) or {}).get("opened_event_id") or 0)
        return cur_oe > 0 and int(oe) != cur_oe

    def set_child_runner(self, runner: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None) -> None:
        self._child_runner = runner
    def tool_schemas(self, *, seat_id: str = "lead") -> list[dict[str, Any]]:
        return resident_tool_schemas(blind=bool(self._seat(seat_id)["blind"]))
    def add_tool(self, name: str, fn: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
        return self.catalog.add_tool(name, fn, **kwargs)
    def add_mcp(self, name: str, *, server: str, tool_name: str, handler: Callable[..., Any], description: str = "") -> dict[str, Any]:
        return self.catalog.add_mcp(name, server=server, tool_name=tool_name, handler=handler, description=description)
    def register_method(self, spec: MethodSpec) -> dict[str, Any]:
        return self.catalog.register_method(spec)

    def dispatch(self, tool_name: str, args: Mapping[str, Any], *, seat_id: str = "lead", issue: str = "default", opened_event_id: int | None = None) -> dict[str, Any]:
        a = dict(args or {})
        if tool_name == "gx_exec":
            return self.gx_exec(
                str(a["command"]), cwd=a.get("cwd"),
                timeout_seconds=(float(a["timeout_seconds"]) if a.get("timeout_seconds") is not None else None),
                inputs=a.get("inputs"), gpus=a.get("gpus"), bg=bool(a.get("bg", False)), seat_id=seat_id,
            )
        if tool_name == "gx_fetch":
            return self.gx_fetch(str(a["url"]), output=a.get("output"), seat_id=seat_id)
        if tool_name == "gx_find":
            return self.gx_find(query=a.get("query"), kind=a.get("kind"), ref=a.get("ref"), seat_id=seat_id)
        if tool_name == "gx_run":
            return self.gx_run(str(a["method"]), inputs=a.get("inputs"), params=a.get("params"), ops=a.get("ops"), op_id=a.get("op_id"), wait=bool(a.get("wait", True)), seat_id=seat_id, issue=issue)
        if tool_name == "gx_delegate":
            return self.gx_delegate(
                str(a["question"]), kind=str(a.get("kind") or "subagent"), module_id=a.get("module_id"),
                refs=a.get("refs"), blind=bool(a.get("blind", False)), background=bool(a.get("background", False)),
                base=a.get("base"), session=a.get("session"), model=a.get("model"), effort=a.get("effort"),
                gpus=a.get("gpus"), seat_id=seat_id, issue=issue,
            )
        if tool_name == "gx_send":
            return self.gx_send(
                str(a["to"]), str(a["text"]), refs=a.get("refs"), relation=a.get("relation"),
                hypothesis_id=a.get("hypothesis_id"), prediction=a.get("prediction"), observation=a.get("observation"),
                retract_ref=a.get("retract_ref"), retract_reason=a.get("retract_reason"),
                seat_id=seat_id, issue=issue, opened_event_id=opened_event_id,
            )
        if tool_name == "gx_publish":
            return self.gx_publish(
                str(a["report"]), refs=a.get("refs"), final=bool(a.get("final", False)),
                verdict=a.get("verdict"), claims=a.get("claims"), retractions=a.get("retractions"),
                require_verified=bool(a.get("require_verified", False)), seat_id=seat_id, issue=issue,
            )
        raise SchemaInvalid(f"unknown tool: {tool_name!r}")

    # ---------------------------------------- Linked-Run & Output Helpers
    def _ancestor_run_ids(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = {self.run_id}
        cur = self.run_id
        for _ in range(32):
            try:
                r = self.store.get_run(cur)
            except Exception:
                break
            parent = (r.get("pins") or {}).get("continued_from")
            if not parent or str(parent) in seen:
                break
            pid = str(parent)
            seen.add(pid)
            out.append(pid)
            cur = pid
        return out

    def _find_artifact_run(self, ref: str) -> str | None:
        for rid in [self.run_id, *self._ancestor_run_ids()]:
            if self.store.conn.execute("SELECT 1 FROM artifacts WHERE ref=? AND run_id=?", (ref, rid)).fetchone() is not None:
                return rid
        return None

    def _link_if_ancestor(self, ref: str) -> str:
        arun = self._find_artifact_run(ref)
        return self._link_ancestor_artifact(arun, ref) if (arun and arun != self.run_id) else ref

    def _attach_compat_methods(self, target: dict[str, Any], *, query: str | None, object_type: str | None = None, media_type: str | None = None, filename: str | None = None, json_schema: str | None = None) -> dict[str, Any]:
        lim = 30 if (query and "compatible=all" in str(query).lower()) else 8
        if compat := self.catalog.compatible_methods_for(object_type=object_type, media_type=media_type, filename=filename, json_schema=json_schema, limit=lim):
            target["compatible_methods"] = compat
        return target

    def _matches_cached_admission(self, meta: Mapping[str, Any], call: Any, *, full: bool = False) -> bool:
        ok = (
            meta.get("capability_version") == call.capability_version
            and meta.get("package_sha") == call.resolved.package_sha
            and meta.get("env_python") == call.env_python
            and list(meta.get("argv_template") or ()) == list(call.argv_template)
            and meta.get("effective_seeds") == call.effective_seeds
        )
        if not ok or not full:
            return ok
        return (
            _norm_launch_env(meta.get("launch_env")) == _norm_launch_env(call.launch_env)
            and meta.get("verifier") == call.verifier
            and meta.get("cwd") == call.cwd
            and list(meta.get("expected_outputs") or ()) == list(call.expected_outputs)
        )

    def _link_ancestor_artifact(self, orig_run: str, orig_ref: str) -> str:
        """Idempotently create a zero-copy CAS link in self.run_id preserving origin_run & retraction lineage."""
        origin_tag = f"continued:{orig_run}:{orig_ref}"
        existing = self.store.conn.execute(
            "SELECT ref FROM artifacts WHERE run_id=? AND origin_ref=? LIMIT 1",
            (self.run_id, origin_tag),
        ).fetchone()
        if existing is not None:
            return str(existing["ref"])
        orig_art = self.artifacts.verify(orig_ref, run_id=orig_run)
        prep = self.artifacts.prepare_file(self.artifacts.blob_path(orig_ref, run_id=orig_run))
        with self.store.tx():
            if existing2 := self.store.conn.execute("SELECT ref FROM artifacts WHERE run_id=? AND origin_ref=? LIMIT 1", (self.run_id, origin_tag)).fetchone():
                return str(existing2["ref"])
            new_art = self.artifacts.register_prepared(self.run_id, prep, media_type=orig_art.media_type, object_type=orig_art.object_type, origin_ref=origin_tag)
            self.store.append(self.run_id, "source.derived", "engine", {"origin_run": self.run_id, "ref": new_art.ref, "parent_edges": [{"origin_run": orig_run, "role": "continued_from", "ref": orig_ref}]}, subject_id=new_art.ref)
            return new_art.ref

    def _root_artifact_key(self, run_id: str, ref: str, origin_ref: str | None = None) -> tuple[str, str]:
        oref = origin_ref
        if oref is None:
            row = self.store.conn.execute("SELECT origin_ref FROM artifacts WHERE run_id=? AND ref=?", (run_id, ref)).fetchone()
            oref = str(row["origin_ref"] or "") if row else ""
        if oref.startswith("continued:"):
            parts = oref.split(":", 2)
            if len(parts) == 3:
                return parts[1], parts[2]
        return run_id, ref

    def list_runs(self) -> list[dict[str, Any]]:
        ancestors = set(self._ancestor_run_ids())
        rows = self.store.conn.execute("SELECT run_id, project_ref, status, pins_json FROM runs ORDER BY rowid DESC LIMIT 50").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            rid = str(r["run_id"])
            pins = strict_json_loads(r["pins_json"], require_object=True) if r["pins_json"] else {}
            m_row = self.store.conn.execute("SELECT event_id, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id DESC LIMIT 1", (rid,)).fetchone()
            ms = None
            if m_row is not None:
                mp = strict_json_loads(m_row["payload_json"], require_object=True)
                ms = {"event_id": int(m_row["event_id"]), "final": bool(mp.get("final")), **{k: mp.get(k) for k in ("claim_verdict", "verification_tier", "report_ref", "evidence_table_ref", "provenance_ref")}}
            out.append({"run_id": rid, "project_ref": str(r["project_ref"]), "status": str(r["status"]), "continued_from": pins.get("continued_from"), "work_subdir": pins.get("work_subdir"), "is_current": rid == self.run_id, "is_ancestor": rid in ancestors, "latest_milestone": ms})
        return out

    def _run_work_dir(self, run_id: str) -> Path:
        if run_id == self.run_id:
            return self.work_dir
        root = self.store.path.parent.resolve()
        try:
            if wsub := (self.store.get_run(run_id).get("pins") or {}).get("work_subdir"):
                return (root / str(wsub)).resolve()
        except Exception:
            pass
        return (root / "work").resolve()

    def _materialize_job_outputs(self, job_id: str, outputs_map: Mapping[str, Any], *, run_id: str | None = None, max_bytes: int = 32 * 1024 * 1024) -> dict[str, str]:
        target_run = run_id or self.run_id
        res_dir = (self.work_dir / "results" / job_id).resolve()
        paths: dict[str, str] = {}
        for oname, ent in outputs_map.items():
            oref = ent.get("artifact_ref") if isinstance(ent, Mapping) else (str(ent) if isinstance(ent, str) else None)
            if not oref:
                continue
            try:
                art, bpath = self.artifacts.describe(str(oref), run_id=target_run), self.artifacts.blob_path(str(oref), run_id=target_run)
            except Exception:
                continue
            raw_rel = str(oname).replace("\\", "/").lstrip("/")
            rel_parts = [p for p in PurePosixPath(raw_rel).parts if p not in ("", ".", "..", "/")]
            if not rel_parts or "\x00" in raw_rel:
                continue
            dest = res_dir.joinpath(*rel_parts).resolve()
            if not dest.is_relative_to(res_dir):
                continue
            if art.bytes <= max_bytes and bpath.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not (dest.is_file() and not dest.is_symlink() and dest.stat().st_size == art.bytes and hashlib.sha256(dest.read_bytes()).hexdigest() == art.sha256):
                    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp"
                    shutil.copyfile(bpath, tmp)
                    os.replace(tmp, dest)
                paths[str(oname)] = str(dest)
            else:
                paths[str(oname)] = str(bpath)
        return paths

    def format_job_summary(self, job_id: str, *, run_id: str | None = None, materialize: bool = True) -> dict[str, Any]:
        target_run = run_id or self.run_id
        row = self.store.conn.execute("SELECT job_id, run_id, op_id, status, science_key, exec_json, admission_ref, completion_ref FROM jobs WHERE job_id=? AND run_id=?", (job_id, target_run)).fetchone()
        if row is None:
            raise SchemaInvalid(f"unknown job_id {job_id!r} in run {target_run!r}")
        out: dict[str, Any] = {"job_id": str(row["job_id"]), "run_id": target_run, "status": str(row["status"]), "science_key": row["science_key"]}
        try:
            out["method"] = self.artifacts.read_json(str(row["admission_ref"]), run_id=target_run).get("capability_version")
        except Exception:
            pass
        ex = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
        for ek in ("cpu_cores", "unknown_reason"):
            if ex.get(ek):
                out[ek] = ex[ek]
        if row["completion_ref"]:
            out["completion_ref"] = str(row["completion_ref"])
            try:
                comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=target_run)
                out["scientific_verdict"] = comp.get("scientific_verdict")
                if "exit_code" in comp:
                    out["exit_code"] = comp.get("exit_code")
                out.update({dk: comp[dk] for dk in ("timed_out", "cancelled", "guard_abort", "integrity_error", "reason", "cleanup_failed_at_exit", "had_rogue_descendants") if comp.get(dk)})
                if comp.get("actual_usage") is not None:
                    out["actual_usage"] = comp.get("actual_usage")
                omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
                out["outputs"] = {k: v.get("artifact_ref") for k, v in omap.items() if isinstance(v, Mapping)}
                if materialize and omap and target_run == self.run_id:
                    out["output_paths"] = self._materialize_job_outputs(job_id, omap, run_id=target_run)
                if out["status"] == "SUCCEEDED" and omap and (m_prev := self._extract_job_metrics_preview(omap, run_id=target_run)):
                    out["metrics_preview"] = m_prev
            except Exception:
                out["completion_corrupt"] = True
        if out["status"] in ("FAILED", "CANCELLED", "OUTCOME_UNKNOWN") and ex.get("job_dir"):
            jdir = Path(str(ex["job_dir"]))
            for lf, key in (("stderr.log", "stderr_tail"), ("stdout.log", "stdout_tail")):
                if (lp := jdir / lf).is_file() and (txt := lp.read_text(encoding="utf-8", errors="replace")[-1200:].strip()):
                    out[key] = txt
        return out

    def format_job_notification(self, payload: Mapping[str, Any]) -> str:
        jid = str(payload.get("job_id") or "")
        try:
            s = self.format_job_summary(jid, materialize=True)
            parts = [f"job_id={jid}", f"method={s.get('method')}", f"status={s['status']}", f"verdict={s.get('scientific_verdict')}"]
            for k, lbl in (("timed_out", "timed_out"), ("reason", "reason"), ("outputs", "outputs"), ("output_paths", "paths"), ("metrics_preview", "metrics")):
                if s.get(k):
                    parts.append(f"{lbl}={s[k]}")
            return "[Job finished]: " + " ".join(parts)
        except Exception:
            return f"[Job finished]: job_id={jid} status={payload.get('status')} verdict={payload.get('scientific_verdict')}"

    def _extract_job_metrics_preview(self, outputs_map: Mapping[str, Any], *, run_id: str) -> dict[str, Any]:
        json_names = [k for k in outputs_map if str(k).lower().endswith(".json")]
        cand = next((p for p in ("gx_metrics.json", "summary.json", "metrics.json", "docking_summary.json", "report.json") if p in outputs_map), json_names[0] if len(json_names) == 1 else None)
        ent = outputs_map.get(cand) if cand else None
        oref = ent.get("artifact_ref") if isinstance(ent, Mapping) and int(ent.get("bytes") or 0) <= 262144 else None
        if not oref:
            return {}
        try:
            doc = self.artifacts.read_json(str(oref), run_id=run_id)
        except Exception:
            return {}
        if not isinstance(doc, Mapping):
            return {}
        skip, out = {"schema", "version", "seed", "batch_size", "folds"}, {}
        def _collect(m: Mapping[str, Any], prefix: str = "") -> None:
            for k, v in m.items():
                if len(out) >= 8:
                    return
                sk, lk = str(k), str(k).lower()
                if lk not in skip and not lk.endswith(("_sha256", "_id", "_ref")) and isinstance(v, (int, float, bool)):
                    out[f"{prefix}{sk}"] = round(v, 4) if (isinstance(v, float) and not isinstance(v, bool)) else v
        for pk in ("gx_metrics", "summary", "metrics", "counts", "stats"):
            if isinstance(sub := doc.get(pk), Mapping):
                _collect(sub, "" if pk == "gx_metrics" else f"{pk}.")
        _collect(doc)
        return out

    def _resolve_exec_input_edge(
        self, spec_item: str, *, base_dir: Path | None = None, auto_seal_local: bool = False, seat_id: str = "lead"
    ) -> tuple[dict[str, Any] | None, str | None]:
        s = str(spec_item or "").strip()
        if not s:
            return None, "empty input reference"
        if (art_run := self._find_artifact_run(s)) is not None:
            return {"origin_run": art_run, "ref": s}, None
        p_raw = Path(s)
        if p_raw.is_absolute():
            cand = p_raw.resolve()
        else:
            bdir = (base_dir or self.work_dir).resolve()
            cand = (bdir / p_raw).resolve()
            if not cand.is_file() and bdir != self.work_dir and (alt := (self.work_dir / p_raw).resolve()).is_file():
                cand = alt
        if not cand.is_file():
            return None, f"unresolved input {s!r}: file not found"
        raw_bytes = cand.read_bytes()
        cur_sha, cand_str = hashlib.sha256(raw_bytes).hexdigest(), str(cand)
        allowed_runs = [self.run_id, *self._ancestor_run_ids()]
        path_was_tracked = False

        for rid in allowed_runs:
            rdir = (self._run_work_dir(rid) / "results").resolve()
            if cand.is_relative_to(rdir):
                rel_res = cand.relative_to(rdir).parts
                if len(rel_res) >= 2:
                    jid, oname_c = rel_res[0], "/".join(rel_res[1:])
                    if jid.startswith("reused_"):
                        sk_pref = jid[7:]
                        reused_evs = [
                            ev["payload"]
                            for ev in reversed(scan_all_events(self.store, rid))
                            if ev["kind"] == "job.reused"
                            and str((ev.get("payload") or {}).get("science_key") or "").startswith(sk_pref)
                        ]
                        if reused_evs:
                            path_was_tracked = True
                            for rp in reused_evs:
                                if str(rp.get("output_name") or "") == oname_c and rp.get("ref"):
                                    try:
                                        rart = self.artifacts.describe(str(rp["ref"]), run_id=rid)
                                        if rart.sha256 == cur_sha:
                                            return {"origin_run": rid, "ref": rart.ref, "output_name": oname_c}, None
                                    except Exception:
                                        pass
                                    break
                    else:
                        jrow = self.store.conn.execute(
                            "SELECT run_id, completion_ref FROM jobs WHERE job_id=? AND run_id=?",
                            (jid, rid),
                        ).fetchone()
                        if jrow is not None:
                            path_was_tracked = True
                            if jrow["completion_ref"]:
                                try:
                                    omap = self.artifacts.read_json(str(jrow["completion_ref"]), run_id=rid).get("outputs") or {}
                                    ent = omap.get(oname_c)
                                    if isinstance(ent, Mapping) and ent.get("artifact_ref") and ent.get("sha256") == cur_sha:
                                        return {"origin_run": rid, "ref": str(ent["artifact_ref"]), "output_name": oname_c}, None
                                except Exception:
                                    pass

        blobs_root = self.artifacts.blobs_dir.resolve()
        if cand.is_relative_to(blobs_root):
            rel_b = cand.relative_to(blobs_root).parts
            if len(rel_b) != 2 or len(rel_b[1]) != 64 or rel_b[0] != rel_b[1][:2] or not all(c in "0123456789abcdef" for c in rel_b[1].lower()):
                return None, f"invalid CAS blob path {s!r}; pass explicit artifact ref"
            expected_sha = rel_b[1].lower()
            if cur_sha != expected_sha:
                return None, f"corrupted CAS blob {s!r}: expected sha256 {expected_sha}, got {cur_sha}"
            arows = self.store.conn.execute(
                f"SELECT run_id, ref, origin_ref FROM artifacts WHERE sha256=? AND run_id IN ({','.join('?' for _ in allowed_runs)})",
                (expected_sha, *allowed_runs),
            ).fetchall()
            root_groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for ar in arows:
                rr, rf = str(ar["run_id"]), str(ar["ref"])
                root_groups.setdefault(self._root_artifact_key(rr, rf, str(ar["origin_ref"] or "")), []).append((rr, rf))
            if len(root_groups) == 1:
                cands_g = next(iter(root_groups.values()))
                chosen = next(((rr, rf) for rr, rf in cands_g if rr == self.run_id), cands_g[0])
                try:
                    self.artifacts.verify(chosen[1], run_id=chosen[0])
                except Exception as exc:
                    return None, f"corrupted CAS blob {s!r}: {exc}"
                return {"origin_run": chosen[0], "ref": chosen[1]}, None
            if len(root_groups) > 1:
                return None, f"ambiguous CAS blob path {s!r} matches {len(root_groups)} distinct artifacts; pass explicit ref instead"
            return None, f"untracked CAS blob path {s!r}; pass explicit artifact ref"

        matched_src_owners: dict[tuple[str, str], dict[str, Any]] = {}
        matched_exec_edge: dict[str, Any] | None = None
        for rid in allowed_runs:
            rwdir = self._run_work_dir(rid)
            for ev in reversed(scan_all_events(self.store, rid)):
                k, p = ev["kind"], ev["payload"]
                if k in ("source.acquired", "source.materialized") and p.get("ref"):
                    rec_abs = ({str(Path(str(p["path"])).resolve())} if p.get("path") else set()) | ({str((rwdir / str(p["rel_path"])).resolve())} if p.get("rel_path") else set())
                    if cand_str in rec_abs:
                        path_was_tracked = True
                        if p.get("sha256") == cur_sha:
                            orun, rf = str(p.get("origin_run") or rid), str(p["ref"])
                            matched_src_owners.setdefault(self._root_artifact_key(orun, rf), {"origin_run": orun, "source_id": p.get("source_id"), "ref": rf})
                elif k == "exec.completed" and matched_exec_edge is None:
                    for so in p.get("sealed_outputs") or ():
                        if isinstance(so, Mapping) and so.get("ref") and so.get("path") and str((rwdir / str(so["path"])).resolve()) == cand_str:
                            path_was_tracked = True
                            if so.get("sha256") == cur_sha:
                                matched_exec_edge = {"origin_run": rid, "ref": str(so["ref"])}
                                break
        if len(matched_src_owners) == 1:
            return next(iter(matched_src_owners.values())), None
        if len(matched_src_owners) > 1:
            return None, f"ambiguous materialized path {s!r} matches {len(matched_src_owners)} distinct acquisitions; pass explicit artifact ref"
        if matched_exec_edge is not None:
            return matched_exec_edge, None
        if path_was_tracked:
            return None, f"tampered tracked path {s!r}: content sha256 differs from sealed record"
        if cand.is_relative_to((self.work_dir / "out").resolve()) and self._has_active_shell_exec():
            return None, f"unfinalized out/ file {s!r} while another gx_exec is active"
        if auto_seal_local:
            from .catalog import _seal_or_reuse_internal
            loc_t = cand.resolve().relative_to(self.work_dir).as_posix() if cand.resolve().is_relative_to(self.work_dir) else str(cand.resolve())
            want_orig = f"path:{seat_id}:{loc_t}"
            ar_dup = self.store.conn.execute(
                "SELECT ref FROM artifacts WHERE run_id=? AND sha256=? AND object_type='gx.local_input/1' AND origin_ref=? ORDER BY rowid DESC LIMIT 1",
                (self.run_id, cur_sha, want_orig),
            ).fetchone()
            if ar_dup is not None:
                dup_ref = str(ar_dup["ref"])
                try:
                    dup_ok = self.artifacts.verify(dup_ref, run_id=self.run_id).sha256 == cur_sha
                except Exception:
                    dup_ok = False
                if not dup_ok:
                    return None, f"corrupted local artifact {dup_ref} for {s!r}"
                dup_val = resolve_validity(self.store, self.artifacts, [self.run_id], [{"origin_run": self.run_id, "ref": dup_ref}])[0]
                if dup_val != "VALID":
                    return None, f"retracted or invalid local artifact {dup_ref} for {s!r} ({dup_val})"
                return {"origin_run": self.run_id, "ref": dup_ref}, None
            art = _seal_or_reuse_internal(self.store, self.artifacts, self.run_id, raw_bytes, media_type=_guess_media_type(cand), object_type="gx.local_input/1", origin_ref=want_orig)
            return {"origin_run": self.run_id, "ref": art.ref}, None
        return None, f"untracked local path {s!r} (acquire via gx_fetch or pass sealed ref for lineage)"

    def _match_exec_rules(self, rel: str, name: str, rules: Sequence[Any], matched_pats: set[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pat, edges, unres in rules:
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(f"out/{rel}", pat):
                matched_pats.add(pat)
                for ed in [*edges, *({"corrupt": True, "ref": f"unresolved:{u}"} for u in unres)]:
                    if ed not in out:
                        out.append(ed)
        return out

    def _prior_exec_out_refs(self) -> dict[tuple[str, str], dict[str, Any]]:
        return {
            (str(so["path"]), str(so["sha256"])): dict(so)
            for prev_ev in scan_all_events(self.store, self.run_id) if prev_ev["kind"] == "exec.completed"
            for so in (prev_ev["payload"].get("sealed_outputs") or ())
            if isinstance(so, Mapping) and so.get("path") and so.get("sha256") and so.get("ref")
        }

    # ------------------------------------------------------------ 1. gx_exec
    def _has_active_shell_exec(self, *, exclude_job_id: str | None = None) -> bool:
        """True if another inline or detached gx_exec is currently active in this workspace."""
        wd_key = str(self.work_dir)
        if any(w == wd_key and j != exclude_job_id for w, j in list(_ACTIVE_INLINE_EXECS)):
            return True
        sh_dir = self.work_dir / ".gx_exec_jobs"
        if sh_dir.is_dir():
            for sf in sh_dir.glob("gxj_sh_*.json"):
                if exclude_job_id and sf.stem == exclude_job_id:
                    continue
                try:
                    d = strict_json_loads(sf.read_bytes(), require_object=True)
                    if d.get("run_id") == self.run_id and not d.get("finalized"):
                        return True
                except Exception:
                    continue
        if exclude_job_id:
            row = self.store.conn.execute(
                "SELECT 1 FROM jobs WHERE run_id=? AND job_id!=? AND status IN ('CREATED','SUBMITTING','RUNNING') AND exec_json LIKE '%\"work_exec\":true%' LIMIT 1",
                (self.run_id, exclude_job_id),
            ).fetchone()
        else:
            row = self.store.conn.execute(
                "SELECT 1 FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING') AND exec_json LIKE '%\"work_exec\":true%' LIMIT 1",
                (self.run_id,),
            ).fetchone()
        return row is not None

    def _prior_exec_out_sigs(self) -> set[tuple[str, int, int, int, int]]:
        return {
            (str(so["path"]), int(so["ino"]), int(so["mtime_ns"]), int(so["ctime_ns"]), int(so["bytes"]))
            for prev_ev in scan_all_events(self.store, self.run_id)
            if prev_ev["kind"] == "exec.completed"
            for so in (prev_ev["payload"].get("sealed_outputs") or ())
            if isinstance(so, Mapping) and so.get("path") and so.get("ino") is not None and so.get("mtime_ns") is not None
        }

    def _seal_changed_out_files(
        self,
        *,
        out_dir: Path,
        before: Mapping[str, Sequence[int]],
        input_rules: Sequence[Any],
        lineage_warnings: list[str],
        seat_id: str,
        rc: int,
        interrupted: bool,
        job_tag: str,
        skip_rels: set[str] | None = None,
        matched_patterns: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[tuple[str, list[dict[str, Any]]]]]:
        sealed: list[dict[str, Any]] = []
        derived_to_log: list[tuple[str, list[dict[str, Any]]]] = []
        matched = matched_patterns if matched_patterns is not None else set()
        prior_out_refs = self._prior_exec_out_refs() if not interrupted else {}
        prior_sigs = self._prior_exec_out_sigs()
        other_active = self._has_active_shell_exec(exclude_job_id=job_tag)
        if not out_dir.is_dir():
            return sealed, derived_to_log
        for p in sorted(out_dir.rglob("*")):
            if not p.is_file() or p.is_symlink() or p.name.startswith(".gxtmp."):
                continue
            rel = p.relative_to(out_dir).as_posix()
            if skip_rels and rel in skip_rels:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            sig = [int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size)]
            if list(before.get(rel) or ()) == sig:
                continue
            if not interrupted and rc != 0 and st.st_size == 0:
                continue
            if (f"out/{rel}", sig[0], sig[1], sig[2], sig[3]) in prior_sigs:
                continue
            explicit_match = any(
                pat != "*" and (fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(p.name, pat) or fnmatch.fnmatch(f"out/{rel}", pat))
                for pat, _, _ in input_rules
            )
            if other_active and not interrupted and not explicit_match:
                cand_edges = self._match_exec_rules(rel, p.name, input_rules, matched)
                if not cand_edges:
                    lineage_warnings.append(
                        f"skipped auto-seal of out/{rel} while another gx_exec is active; declare explicit output path or use gx_run"
                    )
                    continue
                if st.st_size > EXEC_AUTO_SEAL_MAX_BYTES:
                    lineage_warnings.append(
                        f"skipped auto-seal of oversized out/{rel} ({st.st_size} bytes > {EXEC_AUTO_SEAL_MAX_BYTES}; emit gx.dataset_manifest/1 instead)"
                    )
                    continue
                data = p.read_bytes()
                amb_edges = [{"corrupt": True, "ref": f"concurrent_ambiguous_out:{job_tag}:{rel}"}, *cand_edges]
                art = self.artifacts.seal(self.run_id, data, media_type=_guess_media_type(p), object_type="gx.work_output/1", origin_ref=f"exec:{seat_id}:{job_tag}")
                sealed.append({"path": f"out/{rel}", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes, "ino": sig[0], "mtime_ns": sig[1], "ctime_ns": sig[2], "parent_edges": amb_edges})
                derived_to_log.append((art.ref, amb_edges))
                continue
            if st.st_size > EXEC_AUTO_SEAL_MAX_BYTES:
                lineage_warnings.append(
                    f"skipped auto-seal of oversized out/{rel} ({st.st_size} bytes > {EXEC_AUTO_SEAL_MAX_BYTES}; emit gx.dataset_manifest/1 instead)"
                )
                continue
            data = p.read_bytes()
            dsha = hashlib.sha256(data).hexdigest()
            medges = self._match_exec_rules(rel, p.name, input_rules, matched)
            if interrupted:
                medges = [{"corrupt": True, "ref": f"interrupted_exec:{job_tag}:{rel}"}, *medges]
            elif (prev_same := prior_out_refs.get((f"out/{rel}", dsha))) is not None and not medges:
                sealed.append({
                    "path": f"out/{rel}", "ref": str(prev_same["ref"]), "sha256": dsha,
                    "bytes": st.st_size, "ino": sig[0], "mtime_ns": sig[1], "ctime_ns": sig[2],
                    "reused_existing": True,
                })
                continue
            art = self.artifacts.seal(
                self.run_id, data, media_type=_guess_media_type(p),
                object_type="gx.work_output/1", origin_ref=f"exec:{seat_id}:{job_tag}",
            )
            sealed.append({
                "path": f"out/{rel}", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes,
                "ino": sig[0], "mtime_ns": sig[1], "ctime_ns": sig[2],
                **({"parent_edges": medges} if medges else {}),
            })
            if medges:
                derived_to_log.append((art.ref, medges))
        return sealed, derived_to_log

    def _finalize_exec_result(
        self, *, command: str, run_cwd: Path, seat_id: str, rc: int, timed_out: bool, stdout: str, stderr: str,
        out_dir: Path, before: Mapping[str, Sequence[int]],
        input_rules: Sequence[Any], lineage_warnings: list[str],
        job_id: str | None = None, cancelled: bool = False, exec_tag: str | None = None,
    ) -> dict[str, Any]:
        warnings = list(lineage_warnings)
        matched_patterns: set[str] = set()
        interrupted = bool(timed_out or cancelled)
        with open(self.work_dir / ".gx_out_seal.lock", "a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                sealed, derived_to_log = self._seal_changed_out_files(
                    out_dir=out_dir, before=before, input_rules=input_rules, lineage_warnings=warnings,
                    seat_id=seat_id, rc=rc, interrupted=interrupted, job_tag=exec_tag or job_id or "inline",
                    matched_patterns=matched_patterns,
                )
                warnings.extend(
                    f"input lineage pattern {pat!r} matched no newly sealed outputs"
                    for pat, _, _ in input_rules if pat not in matched_patterns
                )
                return self._format_exec_reply(
                    command=command, run_cwd=run_cwd, seat_id=seat_id, rc=rc, timed_out=timed_out,
                    stdout=stdout, stderr=stderr, sealed=sealed, derived_to_log=derived_to_log,
                    lineage_warnings=warnings, job_id=job_id,
                )
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    def _format_exec_reply(
        self, *, command: str, run_cwd: Path, seat_id: str, rc: int, timed_out: bool, stdout: str, stderr: str,
        sealed: list[dict[str, Any]], derived_to_log: Sequence[tuple[str, list[dict[str, Any]]]],
        lineage_warnings: list[str], job_id: str | None = None,
    ) -> dict[str, Any]:
        exec_payload: dict[str, Any] = {
            "command": command[:500], "cwd": str(run_cwd), "returncode": rc,
            "timed_out": timed_out, "sealed_outputs": sealed,
            **({"job_id": job_id} if job_id else {}),
            **({"lineage_warnings": lineage_warnings} if lineage_warnings else {}),
        }
        with self.store.tx():
            for oref, pedges in derived_to_log:
                self.store.append(self.run_id, "source.derived", seat_id, {"origin_run": self.run_id, "ref": oref, "parent_edges": pedges}, subject_id=oref)
            self.store.append(self.run_id, "exec.completed", seat_id, exec_payload, subject_id=job_id)
        out_log_p = err_log_p = None
        if len(stdout or "") > 8000 or len(stderr or "") > 4000:
            ldir = self.work_dir / ".gx_exec_logs"
            ldir.mkdir(exist_ok=True)
            tag = uuid.uuid4().hex[:8]
            if len(stdout or "") > 8000:
                p_o = ldir / f"{tag}.stdout.log"
                p_o.write_text(stdout or "", encoding="utf-8")
                out_log_p = str(p_o)
            if len(stderr or "") > 4000:
                p_e = ldir / f"{tag}.stderr.log"
                p_e.write_text(stderr or "", encoding="utf-8")
                err_log_p = str(p_e)
        out_res: dict[str, Any] = {
            "returncode": rc, "timed_out": timed_out,
            "stdout": (stdout or "")[-8000:], "stderr": (stderr or "")[-4000:], "sealed_outputs": sealed,
            **({"job_id": job_id, "exec_id": job_id} if job_id else {}),
            **({"stdout_truncated": True, "stdout_total_chars": len(stdout), **({"stdout_log_path": out_log_p} if out_log_p else {})} if len(stdout or "") > 8000 else {}),
            **({"stderr_truncated": True, **({"stderr_log_path": err_log_p} if err_log_p else {})} if len(stderr or "") > 4000 else {}),
            **({"lineage_warnings": lineage_warnings} if lineage_warnings else {}),
        }
        if seat_id == "lead" and (pi_pending := sync_steer_inbox(self.work_dir, self.store, self.run_id, target_seat="lead")):
            out_res["pi_steer"] = [{"event_id": m["event_id"], "text": m["text"], "refs": m["refs"]} for m in pi_pending]
        return out_res

    def _detached_shell_state_path(self, job_id: str) -> Path:
        return self.work_dir / ".gx_exec_jobs" / f"{job_id}.json"

    def _poll_detached_shell(self, job_id: str) -> dict[str, Any] | None:
        """Reconcile a foreground-sliced native shell job (zero-kill MCP slice promotion, durable across reopen)."""
        st_path = self._detached_shell_state_path(job_id)
        if not st_path.is_file():
            return None
        lock_path = st_path.with_suffix(".lock")
        with open(lock_path, "a+") as jlfh:
            fcntl.flock(jlfh.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    doc = strict_json_loads(st_path.read_bytes(), require_object=True)
                except Exception:
                    return None
                if doc.get("run_id") != self.run_id:
                    return None
                if doc.get("finalized"):
                    return dict(doc.get("summary") or {"job_id": job_id, "status": str(doc.get("status") or "SUCCEEDED")})
                from ..capabilities import procs as _gx_procs
                pid = int(doc.get("pid") or 0)
                start_ticks = doc.get("start_ticks")
                rc_path = Path(str(doc.get("rc_path") or ""))
                proc = _LOCAL_EXEC_PROCS.get(job_id)
                rc_val: int | None = None
                if proc is not None:
                    polled = proc.poll()
                    if polled is not None:
                        rc_val = int(polled)
                        _LOCAL_EXEC_PROCS.pop(job_id, None)
                if rc_val is None and rc_path.is_file():
                    try:
                        rc_val = int(rc_path.read_text(encoding="utf-8").strip())
                    except Exception:
                        rc_val = None
                    if rc_val is not None and proc is not None:
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
                        _LOCAL_EXEC_PROCS.pop(job_id, None)
                if rc_val is None and pid > 0 and _gx_procs.is_alive(pid, start_ticks):
                    return {"job_id": job_id, "run_id": self.run_id, "method": "exec.shell@1", "status": "RUNNING", "detached": True}
                is_canc = bool(doc.get("cancelled"))
                missing_rc = (not rc_path.is_file()) or (rc_val is None)
                interrupted = is_canc or missing_rc
                eff_rc = -9 if interrupted else int(rc_val)
                out_p, err_p = Path(str(doc.get("stdout_path") or "")), Path(str(doc.get("stderr_path") or ""))
                s_out = out_p.read_text(encoding="utf-8", errors="replace") if out_p.is_file() else ""
                s_err = err_p.read_text(encoding="utf-8", errors="replace") if err_p.is_file() else ""
                if not self.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1", (self.run_id, job_id)).fetchone():
                    rep = self._finalize_exec_result(
                        command=str(doc.get("command") or ""), run_cwd=Path(str(doc.get("cwd") or self.work_dir)),
                        seat_id=str(doc.get("seat_id") or "lead"), rc=eff_rc, timed_out=False,
                        stdout=s_out, stderr=s_err, out_dir=self.work_dir / "out",
                        before=doc.get("pre_out") or {}, input_rules=doc.get("input_rules") or (),
                        lineage_warnings=list(doc.get("lineage_warnings") or ()), job_id=job_id, cancelled=interrupted,
                    )
                    sealed_list = list(rep.get("sealed_outputs") or ())
                else:
                    ev_row = self.store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1", (self.run_id, job_id)).fetchone()
                    sealed_list = list((strict_json_loads(ev_row["payload_json"], require_object=True).get("sealed_outputs") or ()) if ev_row else ())
                status_s = "CANCELLED" if is_canc else ("OUTCOME_UNKNOWN" if missing_rc else ("SUCCEEDED" if eff_rc == 0 else "FAILED"))
                outs_map = {str(s["path"]).removeprefix("out/"): str(s["ref"]) for s in sealed_list if isinstance(s, Mapping) and s.get("path") and s.get("ref")}
                summary = {
                    "job_id": job_id, "run_id": self.run_id, "method": "exec.shell@1", "status": status_s,
                    "exit_code": eff_rc, "outputs": outs_map, "sealed_outputs": sealed_list,
                    **({"cancelled": True} if is_canc else {}),
                    **({"unknown_reason": "process_exited_without_rc"} if (missing_rc and not is_canc) else {}),
                    **({"stdout_tail": s_out[-1200:].strip()} if s_out.strip() else {}),
                    **({"stderr_tail": s_err[-1200:].strip()} if s_err.strip() else {}),
                }
                doc.update({"finalized": True, "status": status_s, "returncode": eff_rc, "summary": summary})
                tmp_st = st_path.with_suffix(".json.tmp")
                tmp_st.write_text(strict_json_dumps(doc), encoding="utf-8")
                os.replace(tmp_st, st_path)
                for fp in (out_p, err_p, rc_path):
                    fp.unlink(missing_ok=True)
                return summary
            finally:
                fcntl.flock(jlfh.fileno(), fcntl.LOCK_UN)

    def _cancel_detached_shell(self, job_id: str, *, reason: str = "cancelled_by_lead") -> dict[str, Any] | None:
        st_path = self._detached_shell_state_path(job_id)
        if not st_path.is_file():
            return None
        lock_path = st_path.with_suffix(".lock")
        with open(lock_path, "a+") as jlfh:
            fcntl.flock(jlfh.fileno(), fcntl.LOCK_EX)
            try:
                doc = strict_json_loads(st_path.read_bytes(), require_object=True)
                if doc.get("run_id") != self.run_id:
                    return None
                if not doc.get("finalized"):
                    from ..capabilities import procs as _gx_procs
                    pid = int(doc.get("pid") or 0)
                    start_ticks = doc.get("start_ticks")
                    rc_path = Path(str(doc.get("rc_path") or ""))
                    proc = _LOCAL_EXEC_PROCS.get(job_id)
                    already_done = (
                        rc_path.is_file()
                        or (proc is not None and proc.poll() is not None)
                        or (pid > 0 and not _gx_procs.is_alive(pid, start_ticks))
                    )
                    if not already_done:
                        if pid > 0:
                            try:
                                os.killpg(pid, signal.SIGKILL)
                            except OSError:
                                try:
                                    os.kill(pid, signal.SIGKILL)
                                except OSError:
                                    pass
                        if proc is not None:
                            _LOCAL_EXEC_PROCS.pop(job_id, None)
                            try:
                                proc.wait(timeout=3.0)
                            except Exception:
                                pass
                        if not rc_path.is_file():
                            doc["cancelled"] = True
                            tmp_st = st_path.with_suffix(".json.tmp")
                            tmp_st.write_text(strict_json_dumps(doc), encoding="utf-8")
                            os.replace(tmp_st, st_path)
            finally:
                fcntl.flock(jlfh.fileno(), fcntl.LOCK_UN)
        summ = self._poll_detached_shell(job_id) or {"status": "CANCELLED"}
        return {"kind": "cancel", "job_id": job_id, "status": summ["status"], "reason": reason}

    def _finalize_compute_exec(self, job_id: str, *, hold_lock: bool = True) -> dict[str, Any] | None:
        """Idempotently materialize detached exec.shell@1 outputs to work/out/ and log per-output lineage."""
        if job_id in self._finalized_work_execs:
            return None
        if self.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1", (self.run_id, job_id)).fetchone():
            self._finalized_work_execs.add(job_id)
            return None
        row = self.store.conn.execute("SELECT status, completion_ref, exec_json FROM jobs WHERE job_id=? AND run_id=?", (job_id, self.run_id)).fetchone()
        if not row or str(row["status"]) not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
            return None
        ex = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
        if not ex.get("work_exec"):
            return None

        def _do() -> dict[str, Any] | None:
            if self.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1", (self.run_id, job_id)).fetchone():
                self._finalized_work_execs.add(job_id)
                return None
            comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=self.run_id) if row["completion_ref"] else {}
            t_out = bool(comp.get("timed_out"))
            is_canc = bool(comp.get("cancelled")) or str(row["status"]) == "CANCELLED"
            is_interrupted = t_out or is_canc or str(row["status"]) == "OUTCOME_UNKNOWN"
            rc_v = -9 if (t_out or is_canc) else int(comp.get("exit_code") if comp.get("exit_code") is not None else (0 if row["status"] == "SUCCEEDED" else 1))
            rules, warnings = (ex.get("work_exec_rules") or ()), list(ex.get("work_exec_warnings") or ())
            out_dir, jdir = self.work_dir / "out", Path(ex.get("job_dir") or "")
            out_dir.mkdir(exist_ok=True)
            out_root = out_dir.resolve()
            sealed: list[dict[str, Any]] = []
            derived_to_log: list[tuple[str, list[dict[str, Any]]]] = []
            matched_pats: set[str] = set()
            installed_rels: set[str] = set()
            comp_items = [
                (rel, ent) for rel, ent in sorted((comp.get("outputs") or {}).items())
                if isinstance(ent, Mapping) and ent.get("artifact_ref")
            ]
            if not is_interrupted and comp_items:
                for rel, _ent in comp_items:
                    dst = (out_dir / rel).resolve()
                    if not dst.is_relative_to(out_root):
                        continue
                    if dst.is_dir():
                        raise IsADirectoryError(f"cannot replace directory with output: {dst}")
                    cur_a = dst.parent
                    while cur_a != out_root and cur_a.is_relative_to(out_root):
                        if (cur_a.exists() or cur_a.is_symlink()) and not cur_a.is_dir():
                            raise FileExistsError(f"ancestor is not a directory: {cur_a}")
                        cur_a = cur_a.parent
                staged: list[tuple[Path, Path, str, Mapping[str, Any]]] = []
                try:
                    for rel, ent in comp_items:
                        dst = (out_dir / rel).resolve()
                        if not dst.is_relative_to(out_root):
                            continue
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        tmp_p = dst.parent / f".gxtmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
                        shutil.copy2(self.artifacts.blob_path(str(ent["artifact_ref"]), run_id=self.run_id), tmp_p)
                        staged.append((tmp_p, dst, rel, ent))
                except Exception:
                    for tmp_p, _, _, _ in staged:
                        tmp_p.unlink(missing_ok=True)
                    raise
                prior_out_refs = self._prior_exec_out_refs()
                for tmp_p, dst, rel, ent in staged:
                    os.replace(tmp_p, dst)
                    installed_rels.add(rel)
                    st_i = dst.stat()
                    oref, asha, abytes = str(ent["artifact_ref"]), str(ent.get("sha256") or ""), int(ent.get("bytes") or 0)
                    medges = self._match_exec_rules(rel, dst.name, rules, matched_pats)
                    im = {"ino": int(st_i.st_ino), "mtime_ns": int(st_i.st_mtime_ns), "ctime_ns": int(st_i.st_ctime_ns)}
                    if (prev_same := prior_out_refs.get((f"out/{rel}", asha))) is not None and not medges:
                        sealed.append({"path": f"out/{rel}", "ref": str(prev_same["ref"]), "sha256": asha, "bytes": abytes, "reused_existing": True, **im})
                        if oref != str(prev_same["ref"]):
                            derived_to_log.append((oref, [{"origin_run": self.run_id, "role": "identical_rewrite", "ref": str(prev_same["ref"])}]))
                        continue
                    sealed.append({"path": f"out/{rel}", "ref": oref, "sha256": asha, "bytes": abytes, **im, **({"parent_edges": medges} if medges else {})})
                    if medges:
                        derived_to_log.append((oref, medges))
            extra_sealed, extra_derived = self._seal_changed_out_files(
                out_dir=out_dir, before=ex.get("work_exec_pre_out") or {}, input_rules=rules,
                lineage_warnings=warnings, seat_id=str(ex.get("work_exec_seat") or "lead"),
                rc=rc_v, interrupted=is_interrupted, job_tag=job_id,
                skip_rels=installed_rels, matched_patterns=matched_pats,
            )
            sealed.extend(extra_sealed)
            derived_to_log.extend(extra_derived)
            warnings.extend(
                f"input lineage pattern {pat!r} matched no newly sealed outputs"
                for pat, _, _ in rules if pat not in matched_pats
            )
            s_out = (jdir / "stdout.log").read_text(encoding="utf-8", errors="replace") if (jdir.is_dir() and (jdir / "stdout.log").is_file()) else ""
            s_err = (jdir / "stderr.log").read_text(encoding="utf-8", errors="replace") if (jdir.is_dir() and (jdir / "stderr.log").is_file()) else ""
            rep = self._format_exec_reply(
                command=str(ex.get("work_exec_cmd") or ""), run_cwd=Path(str(ex.get("work_exec_cwd") or self.work_dir)),
                seat_id=str(ex.get("work_exec_seat") or "lead"), rc=rc_v, timed_out=t_out,
                stdout=s_out, stderr=s_err, sealed=sealed, derived_to_log=derived_to_log,
                lineage_warnings=warnings, job_id=job_id,
            )
            self._finalized_work_execs.add(job_id)
            return rep

        if not hold_lock:
            return _do()
        with open(self.work_dir / ".gx_out_seal.lock", "a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                return _do()
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    def _build_exec_env(self, *, out_dir: Path | None = None, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        sci_py = resolve_default_science_python()
        shim_dir = _ensure_py_shim_dir(self.work_dir, sci_py)
        sci_bins = ([shim_dir] if shim_dir else []) + [str(Path(sci_py).parent)]
        py_parts = [str(self.work_dir), *bio_library_paths(), *([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else ())]
        env = {
            "PATH": os.pathsep.join(dict.fromkeys([*sci_bins, *(p for p in os.environ.get("PATH", "").split(os.pathsep) if p)])),
            "GX_WORK_DIR": str(self.work_dir),
            "PYTHONPATH": os.pathsep.join(dict.fromkeys(py_parts)),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY,
            "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY,
            "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY,
            "NO_PROXY": "localhost,127.0.0.1,::1",
        }
        if out_dir is not None:
            env["GX_OUT_DIR"] = str(out_dir)
        if extra:
            env.update(extra)
        return env

    def _fit_implicit_wall(self, base_wall: int, cpu_t: int) -> int:
        try:
            bst = self.budgets.state(self.budget_ref)
            lim, sp, rs = bst.get("limits") or {}, bst.get("spent") or {}, bst.get("reserved") or {}
            ct = max(1, cpu_t)
            caps = [base_wall]
            for key, mult in (("cpu_seconds", ct), ("wall_seconds", 1)):
                if key in lim and 1.0 <= (rem := float(lim[key]) - float(sp.get(key, 0)) - float(rs.get(key, 0))) < base_wall * mult:
                    caps.append(max(1, int(rem // mult)))
            return min(caps)
        except Exception:
            return base_wall

    def _submit_and_launch_job(self, call: Any, *, reusable: bool = False, extra_exec: Mapping[str, Any] | None = None, finalize_work_execs: bool = True) -> tuple[dict[str, Any], str | None]:
        """Unified ComputeEngine submit + gang-aware GPU queue/launch path shared by gx_run & gx_exec."""
        self._reconcile_and_pump(finalize_work_execs=finalize_work_execs)
        existed = self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call.op_id)).fetchone() is not None
        job = self.engine.submit(call)
        if reusable:
            self._reusable_job_ids.add(job["job_id"])
        if not existed and (reusable or extra_exec):
            with self.store.tx():
                if (jr := self.store.conn.execute("SELECT exec_json FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()) and jr["exec_json"]:
                    ex = strict_json_loads(jr["exec_json"], require_object=True)
                    orig_ex = dict(ex)
                    if reusable:
                        ex["reusable"] = True
                    for k_e, v_e in (extra_exec or {}).items():
                        ex.setdefault(k_e, v_e)
                    if ex != orig_ex:
                        self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(ex), job["job_id"]))
        queued_rule: str | None = None
        if call.resolved.gpu is not None and self._has_waiting_gpu_gang_job(exclude_job_id=job["job_id"]):
            self._reconcile_and_pump(finalize_work_execs=finalize_work_execs)
            job = self.engine.get_job(job["job_id"])
            if job["status"] == "CREATED":
                queued_rule = "gpu_gang_reserved"
        else:
            try:
                job = self._launch_with_cpu_spread(job["job_id"], int(call.resolved.cpu_threads))
            except ResourceDenied as exc:
                rule = str((exc.details or {}).get("rule") or "")
                if self._is_transient_gpu_denial(rule):
                    self._requeue_if_unlaunched(job["job_id"])
                    queued_rule = rule
                else:
                    raise
        return job, queued_rule

    def _wait_job_slice(self, job_id: str, *, wait_cap: float, queued_rule: str | None, finalize_work_execs: bool = True) -> dict[str, Any]:
        if queued_rule:
            self._wait_for_targets(job_ids=[job_id], seat_ids=(), mode="all", timeout_seconds=wait_cap)
            done = self.engine.get_job(job_id)
        else:
            done = self.engine.wait(job_id, timeout_seconds=wait_cap)
        self._attach_item_cache_origins(job_id)
        self._publish_job_cache_from_db(job_id)
        self._reconcile_and_pump(finalize_work_execs=finalize_work_execs)
        return done

    def _exec_via_compute(
        self, command: str, *, run_cwd: Path, timeout_seconds: float | None,
        gpus: int, bg: bool, seat_id: str,
        input_rules: Sequence[tuple[str, list[dict[str, Any]], list[str]]] = (),
        lineage_warnings: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Run a background, GPU, or long-timeout shell command via detached v2 ComputeEngine directly in run_cwd."""
        from ..v2.compute import BoundCall, NamedInputEdge
        from ..v2.ops_policy import compute_science_key, resolve_policy
        from .catalog import v3_limits_provider

        edges: list[Any] = []
        seen_r: set[str] = set()
        for _, es_r, _ in input_rules:
            for ed_r in es_r:
                if (rf := str(ed_r.get("ref") or "")) and rf not in seen_r:
                    seen_r.add(rf)
                    edges.append(NamedInputEdge(role=f"in_{len(edges)}", ref=self._link_if_ancestor(rf), seq=len(edges)))
        wall_s = max(1, int(round(timeout_seconds))) if timeout_seconds is not None else self._fit_implicit_wall(300, 1)
        base_res: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": wall_s, "memory_mib": None}
        if gpus >= 1:
            base_res["gpu"] = {"memory_mib": 8192, "scope": "script_gpu", **({"count": int(gpus)} if gpus > 1 else {})}
        resolved = resolve_policy("exec.shell@1", base_resources=base_res, limits=v3_limits_provider(), enforce_time_limits=(timeout_seconds is not None))
        skey = compute_science_key("exec.shell@1", code_closure=hashlib.sha256(command.encode("utf-8")).hexdigest(), inputs=[{"role": e.role, "seq": e.seq, "sha256": self.artifacts.describe(e.ref, run_id=self.run_id).sha256} for e in edges], params={"cwd": str(run_cwd)})
        extra_ex = {
            "work_exec": True, "work_exec_cmd": command[:500], "work_exec_cwd": str(run_cwd),
            "work_exec_seat": seat_id, "work_exec_rules": [[p, es, us] for p, es, us in input_rules],
            "work_exec_warnings": list(lineage_warnings), "work_exec_pre_out": _stat_out_dir(self.work_dir / "out"),
        }
        call = BoundCall(
            run_id=self.run_id, op_id=f"exec:{uuid.uuid4().hex[:12]}", capability_version="exec.shell@1", science_key=skey,
            resolved=resolved, inputs=tuple(edges), params={}, argv_template=("/bin/sh", "-c", command),
            budget_ref=self.budget_ref, cwd=str(run_cwd), launch_env=self._build_exec_env(),
        )
        job, queued_rule = self._submit_and_launch_job(call, extra_exec=extra_ex)
        out: dict[str, Any] = {"kind": "job", "job_id": job["job_id"], "exec_id": job["job_id"], "detached": True, "gpus": gpus, "status": "QUEUED" if queued_rule else job["status"], **({"queued_reason": queued_rule} if queued_rule else {})}
        if bg:
            return out
        wait_cap = min(float(wall_s) + 15.0, self._mcp_wait_slice()) if timeout_seconds is not None else self._mcp_wait_slice()
        done = self._wait_job_slice(job["job_id"], wait_cap=wait_cap, queued_rule=queued_rule, finalize_work_execs=False)
        out.update(self.format_job_summary(job["job_id"], materialize=True))
        if out["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
            out.update({"still_running": True, "timed_out": False, "hint": f"Command continues in background (MCP wait slice {int(wait_cap)}s); call gx_exec('wait:{job['job_id']}') or gx_exec('cancel:{job['job_id']}')."})
            return out
        res_f = self._finalize_compute_exec(job["job_id"], hold_lock=True)
        if res_f is None:
            comp_d = self.artifacts.read_json(str(done["completion_ref"]), run_id=self.run_id) if done.get("completion_ref") else {}
            res_f = {**out, "returncode": int(comp_d.get("exit_code") if comp_d.get("exit_code") is not None else (0 if out["status"] == "SUCCEEDED" else 1)), "timed_out": bool(comp_d.get("timed_out")), "sealed_outputs": []}
        self._sync_exec_jobs.add(job["job_id"])
        for ob in self.store.pending_outbox(self.run_id):
            if ob["kind"] == "job.terminal" and str((ob.get("payload") or {}).get("job_id") or "") == job["job_id"]:
                self.store.ack(str(ob["idempotency_key"]))
        return res_f

    def apply_branch(self, target: str, *, seat_id: str = "lead") -> dict[str, Any]:
        """Conflict-checked, rollback-safe apply of a completed branch checkpoint back into main work_dir."""
        if seat_id != "lead" or self._seat(seat_id)["blind"]:
            raise ScopeDenied("only lead seat can apply workspace branches into main work_dir")
        from .workspaces import apply_workspace
        self._sync_seats()
        tgt = str(target or "").strip()
        cp_map = self._checkpoint_dirs()
        base_cp_path: Path | None = None
        src_dir: Path | None = None
        if tgt in self._seats and not self._seats[tgt].get("blind"):
            s_info = self._seats[tgt]
            if s_info.get("completed_event_id") is None:
                raise SchemaInvalid(f"branch seat {tgt!r} is still running; wait for completion before apply")
            bcp = s_info.get("base_checkpoint")
            if bcp and str(bcp) in cp_map and cp_map[str(bcp)].is_dir():
                base_cp_path = cp_map[str(bcp)]
            ecp = s_info.get("exit_checkpoint")
            if ecp and str(ecp) in cp_map and cp_map[str(ecp)].is_dir():
                src_dir = cp_map[str(ecp)]
            elif s_info.get("work_dir") and Path(str(s_info["work_dir"])).is_dir():
                src_dir = Path(str(s_info["work_dir"]))
        elif tgt in cp_map and cp_map[tgt].is_dir():
            src_dir = cp_map[tgt]
            for s_info in self._seats.values():
                if s_info.get("exit_checkpoint") == tgt and s_info.get("base_checkpoint") in cp_map:
                    base_cp_path = cp_map[str(s_info["base_checkpoint"])]
                    break
        if src_dir is None or base_cp_path is None:
            raise SchemaInvalid(f"cannot apply branch/checkpoint {tgt!r}: missing base snapshot or immutable exit checkpoint")
        res = apply_workspace(base_cp_path, src_dir, self.work_dir)
        if res.get("applied"):
            with self.store.tx():
                self.store.append(self.run_id, "workspace.applied", seat_id, {"target": tgt, "base_checkpoint_path": str(base_cp_path), "source_dir": str(src_dir), **res}, subject_id=tgt)
        return {"kind": "apply", "target": tgt, **res}

    def gx_exec(
        self, command: str, *, cwd: str | None = None, timeout_seconds: float | None = None,
        inputs: Mapping[str, Any] | Sequence[str] | None = None, gpus: int | None = None,
        bg: bool = False, seat_id: str = "lead",
    ) -> dict[str, Any]:
        if timeout_seconds is not None:
            try:
                tv = float(timeout_seconds)
            except (TypeError, ValueError) as exc:
                raise SchemaInvalid(f"timeout_seconds must be a finite positive number, got {timeout_seconds!r}") from exc
            if not (0 < tv < float("inf")):
                raise SchemaInvalid(f"timeout_seconds must be a finite positive number, got {timeout_seconds!r}")
            timeout_seconds = tv
        if gpus is not None and (isinstance(gpus, bool) or not isinstance(gpus, int) or gpus < 0):
            raise SchemaInvalid(f"gpus must be a non-negative integer, got {gpus!r}")

        seat = self._seat(seat_id)
        if seat["blind"]:
            if inputs or gpus or bg:
                raise ScopeDenied("blind=True seat cannot attach project inputs, GPUs, or detached bg jobs")
            self._ensure_blind_seat(seat)
            res = self._get_blind_sandbox().exec_command(seat_id, command, timeout_seconds=timeout_seconds)
            with self.store.tx():
                self.store.append(self.run_id, "exec.completed", seat_id, {"blind": True, "returncode": res["returncode"]})
            return res

        cmd_s = str(command or "").strip()
        if cmd_s.startswith("apply:"):
            return self.apply_branch(cmd_s.split(":", 1)[1].strip(), seat_id=seat_id)
        if cmd_s.startswith(("wait:gxj_", "cancel:gxj_")):
            op_k, jid = cmd_s.split(":", 1)
            if op_k == "cancel":
                return self.gx_run("cancel", params={"job_id": jid}, seat_id=seat_id)
            return self.gx_run("wait", params={"job_ids": [jid], "timeout_seconds": timeout_seconds or 120.0}, seat_id=seat_id)

        raw_cwd = (self.work_dir / cwd) if cwd else self.work_dir
        run_cwd = raw_cwd.resolve() if cwd else self.work_dir
        raw_map: dict[str, list[str]] = {}
        if inputs is not None:
            if isinstance(inputs, Mapping):
                raw_map = {str(p): ([str(v)] if isinstance(v, str) else [str(x) for x in (v or ())]) for p, v in inputs.items()}
            elif isinstance(inputs, str):
                raw_map = {"*": [inputs]}
            elif isinstance(inputs, Sequence):
                raw_map = {"*": [str(v) for v in inputs]}
            else:
                raise SchemaInvalid("gx_exec inputs must be a mapping {output_glob: [ref_or_path, ...]} or list")

        out_dir = self.work_dir / "out"
        out_dir.mkdir(exist_ok=True)
        _ensure_py_shim_dir(self.work_dir, resolve_default_science_python())
        self._reconcile_and_pump()
        slice_cap = self._mcp_wait_slice()
        use_compute = bool(
            bg
            or (gpus is not None and gpus >= 1)
            or (timeout_seconds is not None and timeout_seconds > slice_cap and self.store.get_run(self.run_id)["status"] == "ACTIVE")
        )

        def _resolve_rules() -> tuple[list[tuple[str, list[dict[str, Any]], list[str]]], list[str]]:
            rules: list[tuple[str, list[dict[str, Any]], list[str]]] = []
            warns: list[str] = []
            for pat, items in raw_map.items():
                edges: list[dict[str, Any]] = []
                unres: list[str] = []
                for item in items:
                    ed, warn = self._resolve_exec_input_edge(item, base_dir=run_cwd, auto_seal_local=True, seat_id=seat_id)
                    if ed is not None:
                        edges.append(ed)
                    else:
                        unres.append(str(item))
                        if warn:
                            warns.append(warn)
                rules.append((pat, edges, unres))
            return rules, warns

        if use_compute:
            input_rules, lineage_warnings = _resolve_rules()
            return self._exec_via_compute(
                command, run_cwd=run_cwd, timeout_seconds=timeout_seconds, gpus=int(gpus or 0), bg=bool(bg),
                seat_id=seat_id, input_rules=input_rules, lineage_warnings=lineage_warnings,
            )

        def _run_inline() -> dict[str, Any]:
            input_rules, lineage_warnings = _resolve_rules()
            before = _stat_out_dir(out_dir)
            sh_dir = self.work_dir / ".gx_exec_jobs"
            sh_dir.mkdir(exist_ok=True)
            jid = f"gxj_sh_{uuid.uuid4().hex[:12]}"
            out_p, err_p, rc_p = sh_dir / f"{jid}.stdout", sh_dir / f"{jid}.stderr", sh_dir / f"{jid}.rc"
            env = {
                **os.environ,
                **self._build_exec_env(out_dir=out_dir, extra={"GX_EXEC_CMD": command, "GX_EXEC_RC_FILE": str(rc_p)}),
            }
            sh_entry = '/bin/sh -c "$GX_EXEC_CMD"; _gx_rc=$?; printf "%s" "$_gx_rc" > "$GX_EXEC_RC_FILE"; exit "$_gx_rc"'
            inline_key = (str(self.work_dir), jid)
            _ACTIVE_INLINE_EXECS.add(inline_key)
            try:
                with out_p.open("wb") as fh_o, err_p.open("wb") as fh_e:
                    proc = subprocess.Popen(
                        ["/bin/sh", "-c", sh_entry], cwd=str(run_cwd), env=env,
                        stdin=subprocess.DEVNULL, stdout=fh_o, stderr=fh_e, start_new_session=True,
                    )
                wait_t = timeout_seconds if timeout_seconds is not None else slice_cap
                timed_out = False
                try:
                    rc = int(proc.wait(timeout=wait_t))
                except subprocess.TimeoutExpired:
                    if timeout_seconds is None:
                        from ..capabilities import procs as _gx_procs
                        _LOCAL_EXEC_PROCS[jid] = proc
                        st_doc = {
                            "job_id": jid, "run_id": self.run_id, "pid": int(proc.pid),
                            "start_ticks": _gx_procs.process_start_ticks(proc.pid, raise_unreadable=False),
                            "command": command[:500], "cwd": str(run_cwd), "seat_id": seat_id,
                            "pre_out": before, "input_rules": [[p, es, us] for p, es, us in input_rules],
                            "lineage_warnings": lineage_warnings, "stdout_path": str(out_p),
                            "stderr_path": str(err_p), "rc_path": str(rc_p), "status": "RUNNING", "finalized": False,
                        }
                        st_file = self._detached_shell_state_path(jid)
                        tmp_sf = st_file.with_suffix(".json.tmp")
                        tmp_sf.write_text(strict_json_dumps(st_doc), encoding="utf-8")
                        os.replace(tmp_sf, st_file)
                        return {
                            "kind": "job", "job_id": jid, "exec_id": jid, "detached": True, "gpus": 0,
                            "status": "RUNNING", "still_running": True, "timed_out": False,
                            "hint": f"Command continues in background (MCP wait slice {int(wait_t)}s); call gx_exec('wait:{jid}') or gx_exec('cancel:{jid}').",
                        }
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    proc.wait()
                    rc = -9
                stdout_s = out_p.read_text(encoding="utf-8", errors="replace") if out_p.is_file() else ""
                stderr_s = err_p.read_text(encoding="utf-8", errors="replace") if err_p.is_file() else ""
                for fp in (out_p, err_p, rc_p):
                    fp.unlink(missing_ok=True)
                return self._finalize_exec_result(
                    command=command, run_cwd=run_cwd, seat_id=seat_id, rc=rc, timed_out=timed_out,
                    stdout=stdout_s, stderr=stderr_s, out_dir=out_dir, before=before,
                    input_rules=input_rules, lineage_warnings=lineage_warnings, exec_tag=jid,
                )
            finally:
                _ACTIVE_INLINE_EXECS.discard(inline_key)

        if not raw_map:
            return _run_inline()
        lock_keys: set[str] = set()
        out_root = out_dir.resolve()
        for pat, items in raw_map.items():
            ps = str(pat).strip().removeprefix("./").removeprefix("out/")
            if ps and not any(ch in ps for ch in "*?["):
                lock_keys.add(ps)
            for it in items:
                its = str(it).strip().removeprefix("./")
                if its.startswith("out/"):
                    lock_keys.add(its[4:])
                else:
                    try:
                        cr = (Path(its) if Path(its).is_absolute() else (run_cwd / its)).resolve()
                        if cr.is_relative_to(out_root):
                            lock_keys.add(cr.relative_to(out_root).as_posix())
                    except Exception:
                        pass
        if not lock_keys:
            return _run_inline()
        sh_lock_dir = self.work_dir / ".gx_exec_jobs"
        sh_lock_dir.mkdir(exist_ok=True)
        held_locks: list[Any] = []
        try:
            for lk in sorted(lock_keys):
                kh = hashlib.sha256(lk.encode("utf-8")).hexdigest()[:16]
                fh_l = open(sh_lock_dir / f".out_{kh}.lock", "a+")
                fcntl.flock(fh_l.fileno(), fcntl.LOCK_EX)
                held_locks.append(fh_l)
            return _run_inline()
        finally:
            for fh_l in reversed(held_locks):
                try:
                    fcntl.flock(fh_l.fileno(), fcntl.LOCK_UN)
                finally:
                    fh_l.close()

    # ------------------------------------------------------------ 2. gx_fetch
    def _resolve_fetch_url(self, raw_url: str) -> str:
        s, low = raw_url.strip(), raw_url.strip().lower()
        if low.startswith("arxiv:"):
            aid = s[6:].strip()
            return f"https://arxiv.org/pdf/{aid[:-4] if aid.lower().endswith('.pdf') else aid}.pdf"
        if low.startswith("doi:"):
            doi = s[4:].strip()
            if self._fetch_transport is _default_proxy_fetch:
                try:
                    raw_meta, _ = _default_proxy_fetch(f"https://api.semanticscholar.org/graph/v1/paper/DOI:{urllib.parse.quote(doi, safe='/')}?fields=openAccessPdf,url")
                    oa = (json.loads(raw_meta.decode("utf-8")) or {}).get("openAccessPdf")
                    if isinstance(oa, Mapping) and isinstance(oa.get("url"), str) and oa["url"].startswith(("http://", "https://")):
                        return str(oa["url"])
                except Exception:
                    pass
            return f"https://doi.org/{doi}"
        if ":" in s and not low.startswith(("http://", "https://")):
            pref, rest = s.split(":", 1)
            if cfg := domain_uri_shorthands().get(pref.strip().lower()):
                rid = rest.strip()
                has_ext = "." in rid and not rid.startswith(".") and not rid.endswith(".")
                stem, ext = rid.rsplit(".", 1) if has_ext else (rid, "")
                return (cfg["with_ext"] if (has_ext and "with_ext" in cfg) else cfg["default"]).format(id=rid, id_upper=rid.upper(), id_lower=rid.lower(), id_quoted=urllib.parse.quote(rid), stem=stem, stem_upper=stem.upper(), ext=ext, ext_lower=ext.lower())
        return s

    def gx_fetch(self, url: str, *, output: str | None = None, seat_id: str = "lead") -> dict[str, Any]:
        if self._seat(seat_id)["blind"]:
            raise ScopeDenied("blind=True seat cannot access network via gx_fetch")
        resolved_url = self._resolve_fetch_url(url)
        data, media_type = self._fetch_transport(resolved_url)
        if data[:8].lstrip().startswith(b"%PDF-"):
            media_type = "application/pdf"
        saved_path: str | None = None
        if output:
            dest = (self.work_dir / output).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            saved_path = str(dest)
        art = self.artifacts.seal(self.run_id, data, media_type=media_type, object_type="gx.fetched/1", origin_ref=f"fetch:{url}")
        src_id = f"fetch:{art.ref}"
        with self.store.tx():
            rel_sv = Path(saved_path).relative_to(self.work_dir).as_posix() if (saved_path and Path(saved_path).is_relative_to(self.work_dir)) else None
            self.store.append(self.run_id, "source.acquired", seat_id, {"origin_run": self.run_id, "source_id": src_id, "ref": art.ref, "sha256": art.sha256, "url": url, "resolved_url": resolved_url, **({"path": saved_path} if saved_path else {}), **({"rel_path": rel_sv} if rel_sv else {})}, subject_id=art.ref)
        out_res: dict[str, Any] = {"ref": art.ref, "source_id": src_id, "sha256": art.sha256, "bytes": art.bytes, "media_type": media_type, "path": saved_path, **({"resolved_url": resolved_url} if resolved_url != url else {})}
        if compat := self.catalog.compatible_methods_for(filename=(output or Path(urllib.parse.urlsplit(resolved_url).path).name or None), media_type=media_type, limit=3, only_general=True):
            if (c_ids := tuple(str(m["id"]) for m in compat)) not in self._fetch_suggested:
                self._fetch_suggested.add(c_ids)
                out_res["compatible_methods"] = list(c_ids)
        return out_res

    # ------------------------------------------------------------ 3. gx_find
    def gx_find(self, *, query: str | None = None, kind: str | None = None, ref: str | None = None, seat_id: str = "lead") -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            info = self._ensure_blind_seat(seat)
            if ref:
                bdir = Path(str(info["bundle_dir"])).resolve()
                cand = (bdir / ref).resolve()
                if cand.parent != bdir or not cand.is_file():
                    raise ScopeDenied("blind=True seat may only preview files inside $GX_BLIND_BUNDLE")
                pm = preview_material(cand, query=query)
                return {"blind": True, "seat_id": seat_id, "kind": "bundle_file", "name": cand.name, "bytes": cand.stat().st_size, **pm}
            return {"blind": True, "seat_id": seat_id, "bundle_dir": info.get("bundle_dir"), "bundle_files": info.get("bundle_files", [])}

        # Auto-reconcile finished jobs, write-through global cache, and launch any queued jobs!
        self._reconcile_and_pump()

        allowed_runs = {self.run_id, *self._ancestor_run_ids()}
        if ref and kind in ("hypothesis", "board", "jobs", "provenance", "events") and ref not in allowed_runs:
            raise ScopeDenied(f"run_id {ref!r} is not current or linked ancestor of {self.run_id!r}")
        target_run = ref if (ref and kind in ("hypothesis", "board", "jobs", "provenance", "events")) else self.run_id

        kind_norm = "skill" if (kind or "").strip().lower() == "skills" else kind
        if kind_norm in ("hypothesis", "board"):
            q_low = (query or "").strip().lower()
            full_board = fold_with_provenance(self.store, self.artifacts, target_run)
            return {"kind": "board", "run_id": target_run, "board": full_board if q_low == "full" else summarize_board(full_board, view=(q_low if q_low in ("frontier", "compare") else "summary"))}
        if kind_norm in ("branches", "checkpoints"):
            return self._list_branches_and_checkpoints(kind_norm)
        if kind_norm == "memory":
            from gx_libs.services.study_memory import query_study_memory_for_run
            return query_study_memory_for_run(self.store, self.run_id, query=query)
        if kind_norm == "provenance":
            return {"kind": "provenance", "provenance": build_run_provenance(self.store, self.artifacts, target_run)}
        if kind_norm == "runs":
            return {"kind": "runs", "current_run_id": self.run_id, "runs": self.list_runs()}
        if kind_norm == "jobs":
            lim = 500 if (query or "").strip().lower() == "all" else 100
            rows = self.store.conn.execute("SELECT job_id FROM jobs WHERE run_id=? ORDER BY rowid DESC LIMIT ?", (target_run, lim)).fetchall()
            return {"kind": "jobs", "run_id": target_run, "jobs": [self.format_job_summary(str(r["job_id"]), run_id=target_run, materialize=False) for r in rows]}
        if kind_norm == "inbox":
            min_i = int((self._seats.get(seat_id) or {}).get("opened_event_id") or 0) if seat_id != "lead" else 0
            msgs = [ev["payload"] for ev in scan_all_events(self.store, self.run_id, after_event_id=min_i) if ev["kind"] == "message.sent" and (ev["payload"].get("to") == seat_id or (not seat["blind"] and ev["payload"].get("to") == "all")) and not self.is_stale_sender_message(ev["payload"])]
            return {"kind": "inbox", "seat_id": seat_id, "messages": msgs[-50:]}
        if kind_norm == "events":
            return {"kind": "events", "run_id": target_run, "events": scan_all_events(self.store, target_run)[-50:]}

        if ref:
            if (sh_info := self._poll_detached_shell(ref)) is not None:
                return {"kind": "job", **sh_info}
            if (jrow := self.store.conn.execute("SELECT job_id, run_id FROM jobs WHERE job_id=?", (ref,)).fetchone()) and str(jrow["run_id"]) in allowed_runs:
                jrun, job = str(jrow["run_id"]), self.engine.get_job(ref)
                out = {"kind": "job", **job, **self.format_job_summary(ref, run_id=jrun, materialize=(jrun == self.run_id))}
                if job.get("completion_ref"):
                    out["completion"] = self.artifacts.read_json(str(job["completion_ref"]), run_id=jrun)
                return out
            self._sync_seats()
            if ref in self._seats and ref != "lead":
                sinfo, min_eid = self._seats[ref], int(self._seats[ref].get("opened_event_id") or 0)
                evs_s = scan_all_events(self.store, self.run_id, after_event_id=min_eid)
                comp_ev = next((ev["payload"] for ev in reversed(evs_s) if ev["kind"] == "subagent.completed" and str(ev.get("subject_id") or ev["payload"].get("seat_id") or "") == ref and (ev["payload"].get("opened_event_id") is None or int(ev["payload"]["opened_event_id"]) == min_eid)), None)
                msgs_s = [{"event_id": int(ev["event_id"]), **ev["payload"]} for ev in evs_s if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or ev.get("actor") or "") == ref and (ev["payload"].get("opened_event_id") is None or min_eid <= 0 or int(ev["payload"]["opened_event_id"]) == min_eid)]
                return {"kind": "subagent", "seat_id": ref, "blind": bool(sinfo.get("blind")), "question": sinfo.get("question", ""), "opened_event_id": min_eid, "status": ("COMPLETED" if comp_ev and not comp_ev.get("error") and int(comp_ev.get("returncode") or 0) == 0 else ("FAILED" if comp_ev else "RUNNING")), "completion": comp_ev, "messages": msgs_s}
            if kind_norm == "skill":
                if (sk := read_optional_skill(ref)) is not None:
                    return sk
                raise SchemaInvalid(f"unknown skill: {ref!r}")
            if kind_norm == "method" and (card := self.catalog.describe_method(ref, work_dir=self.work_dir)) is not None:
                return {**card, "kind": "method_card"}
            if (art_run := self._find_artifact_run(ref)) is not None:
                art, bpath = self.artifacts.describe(ref, run_id=art_run), self.artifacts.blob_path(ref, run_id=art_run)
                pm = preview_material(bpath, media_type=art.media_type, query=query)
                res_art = {"kind": "artifact", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes, "media_type": art.media_type, "object_type": art.object_type, "blob_path": str(bpath), **({"origin_run": art_run} if art_run != self.run_id else {}), **pm}
                src_j = art.origin_ref if (art.origin_ref and self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, art_run)).fetchone()) else None
                inferred_fn = validate_or_infer_upstream_output_name(self.store, self.artifacts, art_run, art, src_ref=src_j) or art.origin_ref
                j_schema = pm["preview"].get("schema") if isinstance(pm.get("preview"), Mapping) and isinstance(pm["preview"].get("schema"), str) else None
                if not j_schema and ("json" in (art.media_type or "").lower() or str(inferred_fn or "").lower().endswith(".json")) and art.bytes <= 2_097_152:
                    try:
                        if isinstance(jdoc := strict_json_loads(bpath.read_bytes()), Mapping) and isinstance(jdoc.get("schema"), str):
                            j_schema = jdoc["schema"]
                    except Exception:
                        pass
                return self._attach_compat_methods(res_art, query=query, object_type=art.object_type, media_type=art.media_type, filename=inferred_fn, json_schema=j_schema)
            if (cand := (Path(ref) if Path(ref).is_absolute() else (self.work_dir / ref))).is_file():
                pm = preview_material(cand, query=query)
                return self._attach_compat_methods({"kind": "file", "path": str(cand.resolve()), "bytes": cand.stat().st_size, **pm}, query=query, filename=cand.name, json_schema=(pm["preview"].get("schema") if isinstance(pm.get("preview"), Mapping) and isinstance(pm["preview"].get("schema"), str) else None))
            if kind_norm == "database":
                if (db_doc := read_database(ref)) is not None:
                    return db_doc
                raise SchemaInvalid(f"unknown database: {ref!r}")
            if (card := self.catalog.describe_method(ref, work_dir=self.work_dir)) is not None:
                return {**card, "kind": "method_card"}
            if (sk := read_optional_skill(ref)) is not None:
                return sk
            if (db_doc := read_database(ref)) is not None:
                return db_doc
            self.artifacts.describe(ref, run_id=self.run_id)

        anc_dirs = [self._run_work_dir(ar) for ar in self._ancestor_run_ids()]
        is_default_browse = (not (query or "").strip()) and (not kind_norm)
        use_compact = is_default_browse or (bool((query or "").strip()) and (kind_norm is None))
        items = self.catalog.search(query=query, kind=kind_norm, limit=(6 if is_default_browse else (8 if use_compact else 30)), extra_work_dirs=anc_dirs, compact=use_compact)
        cat_res: dict[str, Any] = {"kind": "catalog", "items": items}
        if is_default_browse:
            cat_res["hint"] = "Use gx_find(ref=<id>) for full method card/source_path, or query='...'."
            if skills_avail := [s["id"] for s in discover_optional_skills()]:
                cat_res["skills_available"] = skills_avail
            if dbs_avail := [d["id"] for d in discover_databases()]:
                cat_res["databases_available"] = dbs_avail
        return cat_res

    def _resolve_input_edges(self, inputs: Sequence[Mapping[str, Any]] | None, *, seat_id: str, op_id: str | None = None) -> list[dict[str, Any]]:
        """Accept artifact refs OR local workspace file paths (`path` or file-path `ref`) transparently."""
        prior_by_slot: dict[tuple[str, int], tuple[str | None, str, str]] = {}
        if op_id:
            jrow = self.store.conn.execute("SELECT admission_ref FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1", (self.run_id, op_id)).fetchone()
            if jrow is not None and jrow["admission_ref"]:
                try:
                    for inp in (self.artifacts.read_json(str(jrow["admission_ref"]), run_id=self.run_id).get("inputs") or ()):
                        if isinstance(inp, Mapping) and inp.get("role") and inp.get("artifact_ref") and inp.get("sha256"):
                            prior_by_slot[(str(inp["role"]), int(inp.get("seq", 0)))] = (inp.get("output"), str(inp["sha256"]), str(inp["artifact_ref"]))
                except Exception:
                    pass
            if not prior_by_slot:
                irow = self.store.conn.execute("SELECT response_json FROM idempotency WHERE run_id=? AND op_id=?", (self.run_id, op_id)).fetchone()
                if irow and irow["response_json"]:
                    try:
                        iresp = strict_json_loads(irow["response_json"], require_object=True)
                        out_aref = str(iresp.get("artifact_ref") or (next((v for v in (iresp.get("outputs") or {}).values() if v), "") if isinstance(iresp.get("outputs"), Mapping) else ""))
                        drow = self.store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='source.derived' AND subject_id=? ORDER BY event_id ASC LIMIT 1", (self.run_id, out_aref)).fetchone() if out_aref else None
                        if drow and drow["payload_json"]:
                            p_rc: dict[str, int] = {}
                            for pe in strict_json_loads(drow["payload_json"], require_object=True).get("parent_edges") or ():
                                if not isinstance(pe, Mapping) or not pe.get("ref"):
                                    continue
                                prole = str(pe.get("role") or "")
                                pseq = p_rc.get(prole, 0)
                                p_rc[prole] = pseq + 1
                                try:
                                    part = self.artifacts.describe(str(pe["ref"]), run_id=self.run_id)
                                except Exception:
                                    continue
                                if part.object_type == "gx.local_input/1":
                                    pname = pe.get("output") or (part.origin_ref.split(":", 2)[2] if part.origin_ref and part.origin_ref.startswith("path:") and len(part.origin_ref.split(":", 2)) == 3 else None)
                                    prior_by_slot[(prole, pseq)] = (pname, part.sha256, part.ref)
                    except Exception:
                        pass
        role_counts: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for raw in inputs or ():
            e = dict(raw)
            role = str(e.get("role") or "")
            seq = role_counts.get(role, 0)
            role_counts[role] = seq + 1
            local_path, ref_val = e.get("path"), e.get("ref")
            if not local_path and isinstance(ref_val, str):
                art_run = self._find_artifact_run(ref_val)
                if art_run is not None and art_run != self.run_id:
                    e["ref"] = self._link_ancestor_artifact(art_run, ref_val)
                elif art_run is None and (cand_r := (Path(ref_val) if Path(ref_val).is_absolute() else (self.work_dir / ref_val))).is_file():
                    local_path = str(cand_r)
            if local_path:
                cand = Path(str(local_path)) if Path(str(local_path)).is_absolute() else (self.work_dir / str(local_path))
                if not cand.is_file():
                    raise SchemaInvalid(f"input file not found: {local_path!r}")
                cand_res = cand.resolve()
                if cand_res.is_relative_to(self.work_dir):
                    rel_cand = cand_res.relative_to(self.work_dir).as_posix()
                    if "/" in rel_cand and not rel_cand.startswith("out/"):
                        e.setdefault("rel_path", rel_cand)
                data = cand.read_bytes()
                sha, out_name = hashlib.sha256(data).hexdigest(), e.get("output") or cand.name
                tracked_ed, track_warn = self._resolve_exec_input_edge(str(cand))
                if tracked_ed is not None and tracked_ed.get("ref"):
                    t_run, t_ref = str(tracked_ed.get("origin_run") or self.run_id), str(tracked_ed["ref"])
                    e["ref"] = self._link_ancestor_artifact(t_run, t_ref) if t_run != self.run_id else t_ref
                    if tracked_ed.get("output_name"):
                        e.setdefault("output", str(tracked_ed["output_name"]))
                    elif not cand.resolve().is_relative_to(self.artifacts.blobs_dir.resolve()):
                        t_art = self.artifacts.describe(e["ref"], run_id=self.run_id)
                        has_prod = bool(t_art.origin_ref and (t_art.origin_ref.startswith(("reused:", "continued:")) or self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (t_art.origin_ref,)).fetchone()))
                        if not has_prod:
                            e.setdefault("output", cand.name)
                elif cand.resolve().is_relative_to(self.artifacts.blobs_dir.resolve()) or (track_warn and track_warn.startswith(("ambiguous ", "tampered ", "unfinalized "))):
                    raise SchemaInvalid(track_warn or f"invalid or ambiguous input path {local_path!r}; pass explicit artifact ref")
                else:
                    loc_tag = cand.resolve().relative_to(self.work_dir).as_posix() if cand.resolve().is_relative_to(self.work_dir) else str(cand.resolve())
                    want_orig = f"path:{seat_id}:{loc_tag}"
                    reused_ref: str | None = None
                    if (prior := prior_by_slot.get((role, seq))) is not None and prior[0] == out_name and prior[1] == sha:
                        try:
                            p_art = self.artifacts.verify(prior[2], run_id=self.run_id)
                            if p_art.sha256 == sha and (p_art.origin_ref == want_orig or (loc_tag == cand.name and p_art.origin_ref == f"path:{seat_id}:{cand.name}")):
                                reused_ref = p_art.ref
                        except Exception:
                            pass
                    if reused_ref is None:
                        ar_dup = self.store.conn.execute(
                            "SELECT ref FROM artifacts WHERE run_id=? AND sha256=? AND object_type='gx.local_input/1' AND origin_ref=? ORDER BY rowid DESC LIMIT 1",
                            (self.run_id, sha, want_orig),
                        ).fetchone()
                        if ar_dup is not None:
                            dup_ref = str(ar_dup["ref"])
                            try:
                                dup_ok = self.artifacts.verify(dup_ref, run_id=self.run_id).sha256 == sha
                            except Exception:
                                dup_ok = False
                            if not dup_ok:
                                raise SchemaInvalid(f"input path {local_path!r} matches corrupted local artifact {dup_ref}")
                            dup_val = resolve_validity(self.store, self.artifacts, [self.run_id], [{"origin_run": self.run_id, "ref": dup_ref}])[0]
                            if dup_val != "VALID":
                                raise SchemaInvalid(f"input path {local_path!r} matches {dup_val} local artifact {dup_ref}; replace or update the input")
                            reused_ref = dup_ref
                    e["ref"] = reused_ref or self.artifacts.seal(self.run_id, data, media_type=_guess_media_type(cand), object_type="gx.local_input/1", origin_ref=want_orig).ref
                    e.setdefault("output", cand.name)
                e.pop("path", None)
            elif e.get("ref") and not e.get("rel_path"):
                ev_r = self.store.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND subject_id=? AND kind IN ('source.acquired','source.materialized') ORDER BY event_id DESC LIMIT 1",
                    (self.run_id, str(e["ref"])),
                ).fetchone()
                if ev_r and ev_r["payload_json"]:
                    try:
                        rp_ev = str(strict_json_loads(ev_r["payload_json"], require_object=True).get("rel_path") or "").strip()
                        if "/" in rp_ev and not rp_ev.startswith("out/"):
                            e["rel_path"] = rp_ev
                    except Exception:
                        pass
            out.append(e)
        return out

    def _launch_with_cpu_spread(self, job_id: str, cpu_threads: int, *, gpu_opts: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Spread concurrent jobs across least-loaded CPU cores at launch boundary (multi-process safe, STAGE0_DIFF=0)."""
        if self.engine.get_job(job_id)["status"] != "CREATED" or not (hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity")):
            return self.engine.launch(job_id, owner="host", gpu_opts=gpu_opts)
        with _CPU_LAUNCH_LOCK:
            try:
                orig_aff = set(os.sched_getaffinity(0))
            except OSError:
                return self.engine.launch(job_id, owner="host", gpu_opts=gpu_opts)
            avail, needed, now_s, chosen = sorted(orig_aff), max(1, int(cpu_threads)), time.time(), None
            if len(avail) < needed:
                return self.engine.launch(job_id, owner="host", gpu_opts=gpu_opts)
            with self.store.tx():
                cur_row = self.store.conn.execute("SELECT status, exec_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if cur_row is not None and cur_row["status"] == "CREATED":
                    loads = {c: 0 for c in avail}
                    for r in self.store.conn.execute("SELECT job_id, status, exec_json FROM jobs WHERE status IN ('CREATED', 'SUBMITTING', 'RUNNING') AND job_id != ?", (job_id,)).fetchall():
                        try:
                            ex = strict_json_loads(r["exec_json"], require_object=True)
                        except Exception:
                            continue
                        cores = ex.get("cpu_cores")
                        if not cores or (r["status"] == "CREATED" and (not isinstance(ex.get("cpu_cores_ts"), (int, float)) or (now_s - float(ex["cpu_cores_ts"])) > 60.0)):
                            continue
                        if ex.get("job_dir") and (opath := Path(str(ex["job_dir"])) / "outcome.json").is_file():
                            try:
                                if "started" in strict_json_loads(opath.read_bytes(), require_object=True):
                                    continue
                            except Exception:
                                pass
                        for c in cores:
                            if isinstance(c, int) and c in loads:
                                loads[c] += 1
                    chosen = sorted(avail, key=lambda c: (loads[c], c))[:needed]
                    cur_ex = {**strict_json_loads(cur_row["exec_json"], require_object=True), "cpu_cores": chosen, "cpu_cores_ts": now_s}
                    self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(cur_ex), job_id))
            if chosen is None:
                return self.engine.launch(job_id, owner="host", gpu_opts=gpu_opts)
            try:
                if len(chosen) < len(avail):
                    os.sched_setaffinity(0, set(chosen))
                return self.engine.launch(job_id, owner="host", gpu_opts=gpu_opts)
            except BaseException:
                try:
                    with self.store.tx():
                        r_fail = self.store.conn.execute("SELECT status, exec_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                        if r_fail is not None and r_fail["status"] == "CREATED":
                            ex_f = strict_json_loads(r_fail["exec_json"], require_object=True)
                            ex_f.pop("cpu_cores", None)
                            ex_f.pop("cpu_cores_ts", None)
                            self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(ex_f), job_id))
                    if self.engine.get_job(job_id)["status"] == "CREATED":
                        self.engine.cancel(job_id, owner="host", reason="launch_failed_before_start")
                except Exception:
                    pass
                raise
            finally:
                os.sched_setaffinity(0, orig_aff)

    def _reuse_request_sha(self, call: Any, in_list: Sequence[Mapping[str, Any]]) -> str:
        """Bind request identity to BOTH bound source instances AND content SHA-256 (closes F6)."""
        input_sig = [
            {
                "role": e.get("role"), "output": e.get("output"),
                "ref": str(e["ref"]), "origin_run": str(e.get("origin_run") or self.run_id),
                "sha256": self.artifacts.describe(str(e["ref"]), run_id=self.run_id).sha256,
            }
            for e in in_list
        ]
        return canonical_sha256({
            "reuse": True, "capability_version": call.capability_version, "science_key": call.science_key,
            "argv_template": list(call.argv_template), "env_python": call.env_python,
            "launch_env": _norm_launch_env(call.launch_env), "effective_seeds": call.effective_seeds,
            "verifier": call.verifier, "inputs": input_sig,
        })

    def _validate_reuse_replay(self, cached: Mapping[str, Any], in_list: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        """Revalidate historical idempotent reuse response against LIVE blobs & local/external R15 state (closes F7 & P0-02)."""
        outs = cached.get("outputs") if isinstance(cached.get("outputs"), Mapping) else {}
        if not outs:
            return None
        for oref in outs.values():
            if not oref:
                return None
            try:
                self.artifacts.verify(str(oref), run_id=self.run_id)
            except Exception:
                return None
        edges = [{"origin_run": self.run_id, "ref": str(oref)} for oref in outs.values() if oref] + [
            {"origin_run": str(e.get("origin_run") or self.run_id), "ref": str(e["ref"])} for e in in_list if e.get("ref")
        ]
        st, _, _ = resolve_validity(self.store, self.artifacts, [self.run_id], edges)
        return dict(cached) if st == "VALID" else None

    def _check_reuse_idempotency(self, call: Any, in_list: Sequence[Mapping[str, Any]], call_op: str) -> tuple[str | None, dict[str, Any] | None]:
        """Shared reuse idempotency gate: returns (None, None) if already a real job, (req_sha, valid_replay_or_None) otherwise."""
        if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call_op)).fetchone() is not None:
            return None, None
        req_sha = self._reuse_request_sha(call, in_list)
        row_id = self.store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (self.run_id, call_op)).fetchone()
        if row_id is not None:
            if row_id["request_sha"] != req_sha:
                raise IdempotencyConflict(f"op_id {call_op!r} reused with different payload")
            if row_id["response_json"]:
                cached_doc = strict_json_loads(row_id["response_json"], require_object=True)
                if (valid_rep := self._validate_reuse_replay(cached_doc, in_list)) is not None:
                    return req_sha, valid_rep
                if cached_doc.get("reused"):
                    outs_c = cached_doc.get("outputs") if isinstance(cached_doc.get("outputs"), Mapping) else {}
                    r_rows = self.store.conn.execute("SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind='source.retracted'", (self.run_id,)).fetchall()
                    local_r = {str(r["subject_id"]) for r in r_rows if r["subject_id"]} | {str(p["ref"]) for r in r_rows if r["payload_json"] for p in (strict_json_loads(r["payload_json"], require_object=True),) if p.get("ref")}
                    if any(str(v) in local_r for v in outs_c.values() if v):
                        return req_sha, {**cached_doc, "validity": "RETRACTED"}
                    with self.store.tx():
                        self.store.conn.execute("DELETE FROM idempotency WHERE run_id=? AND op_id=? AND request_sha=?", (self.run_id, call_op, req_sha))
                    return None, None
                return None, None
        return req_sha, None

    def _try_reuse(self, *, spec: MethodSpec, call: Any, in_list: Sequence[Mapping[str, Any]], call_op: str) -> dict[str, Any] | None:
        req_sha, replay = self._check_reuse_idempotency(call, in_list, call_op)
        if replay is not None:
            return replay
        if req_sha is None:
            return None
        return (
            self._try_cross_run_reuse(spec=spec, call=call, in_list=in_list, call_op=call_op, req_sha=req_sha)
            or self._try_global_cache_reuse(spec=spec, call=call, in_list=in_list, call_op=call_op, req_sha=req_sha)
        )

    def _try_cross_run_reuse(self, *, spec: MethodSpec, call: Any, in_list: Sequence[Mapping[str, Any]], call_op: str, req_sha: str) -> dict[str, Any] | None:
        cands = self.store.conn.execute("SELECT job_id, run_id, admission_ref, completion_ref, exec_json FROM jobs WHERE science_key=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL ORDER BY rowid DESC", (call.science_key,)).fetchall()
        for row in cands:
            if row["exec_json"]:
                try:
                    if strict_json_loads(row["exec_json"], require_object=True).get("reusable") is False:
                        continue
                except Exception:
                    continue
            cand_job_id, cand_run_id = str(row["job_id"]), str(row["run_id"])
            try:
                cand_adm = self.artifacts.read_json(str(row["admission_ref"]), run_id=cand_run_id)
                cand_comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=cand_run_id)
            except Exception:
                continue
            if cand_comp.get("status") != "SUCCEEDED" or not self._matches_cached_admission(cand_adm, call, full=True):
                continue
            if not self._attach_item_cache_origins(cand_job_id, run_id=cand_run_id):
                continue
            outputs_map = cand_comp.get("outputs") if isinstance(cand_comp.get("outputs"), Mapping) else {}
            if not outputs_map or self._is_partial_batch_outputs(outputs_map, run_id=cand_run_id):
                continue
            if call.verifier:
                rec_ref = cand_comp.get("verification_receipt_ref")
                if cand_comp.get("scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED") or not rec_ref:
                    continue
                try:
                    rec_doc = self.artifacts.read_json(str(rec_ref), run_id=cand_run_id)
                except Exception:
                    continue
                if rec_doc.get("overall_scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED"):
                    continue
                if isinstance(elig := rec_doc.get("consumption_eligibility"), list) and elig:
                    elig_by: dict[str, list[str]] = {}
                    for r in elig:
                        if isinstance(r, Mapping) and r.get("output_name"):
                            elig_by.setdefault(str(r["output_name"]), []).append(str(r.get("eligibility_status") or r.get("status") or "").upper())
                    if any((not elig_by.get(str(on))) or any(st not in ("ELIGIBLE", "PASS") for st in elig_by[str(on)]) for on in outputs_map):
                        continue
            try:
                verified_outs = [(str(oname), self.artifacts.verify(str(ent["artifact_ref"]), run_id=cand_run_id)) for oname, ent in sorted(outputs_map.items()) if isinstance(ent, Mapping) and ent.get("artifact_ref")]
                if len(verified_outs) != len(outputs_map):
                    continue
            except Exception:
                continue
            check_edges = (
                [{"origin_run": cand_run_id, "ref": str(inp["artifact_ref"])} for inp in (cand_adm.get("inputs") or ()) if isinstance(inp, Mapping) and inp.get("artifact_ref")]
                + [{"origin_run": cand_run_id, "ref": art.ref} for _n, art in verified_outs]
                + [{"origin_run": self.run_id, "ref": str(e["ref"])} for e in in_list if e.get("ref")]
            )
            rstat, _, graph = resolve_validity(self.store, self.artifacts, [cand_run_id, self.run_id], check_edges)
            if rstat != "VALID":
                continue
            items_to_commit = [
                (
                    oname, old_art.media_type, old_art.object_type, f"reused:{cand_run_id}:{cand_job_id}:{old_art.ref}",
                    self.artifacts.prepare_file(self.artifacts.blob_path(old_art.ref, run_id=cand_run_id)),
                    {"origin_run": cand_run_id, "role": "reused_from", "ref": old_art.ref},
                    {"reused_from_run": cand_run_id, "reused_from_job": cand_job_id, "reused_from_ref": old_art.ref, "scientific_verdict": cand_comp.get("scientific_verdict")},
                )
                for oname, old_art in verified_outs
            ]
            res_c, conc_retract = self._commit_reused_outputs(
                spec=spec, call=call, in_list=in_list, call_op=call_op, req_sha=req_sha,
                items=items_to_commit, run_heads=graph["run_heads"],
                extra_res={"reused_from_run": cand_run_id, "reused_from_job": cand_job_id, "scientific_verdict": cand_comp.get("scientific_verdict")},
            )
            if res_c is not None:
                return res_c
            if conc_retract:
                continue
        return None

    def _commit_reused_outputs(
        self, *, spec: MethodSpec, call: Any, in_list: Sequence[Mapping[str, Any]], call_op: str, req_sha: str,
        items: Sequence[tuple[str, str, str, str, Any, Mapping[str, Any] | None, Mapping[str, Any]]],
        extra_res: Mapping[str, Any], run_heads: Mapping[str, int] | None = None,
        pre_commit_check: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Shared atomic idempotent registration for both cross-run and verified global-cache reuse."""
        cur_parents = [{"origin_run": self.run_id, "role": e.get("role"), "ref": str(e["ref"])} for e in in_list if e.get("ref")]
        new_outputs: dict[str, str] = {}
        with self.store.tx():
            if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call_op)).fetchone() is not None:
                return None, False
            is_new, existing_res = self.store.begin_idempotent(self.run_id, call_op, req_sha)
            if not is_new and existing_res is not None:
                valid_ex = self._validate_reuse_replay(existing_res, in_list)
                return (valid_ex, False) if valid_ex is not None else (None, True)
            if (run_heads is not None and has_concurrent_retraction(self.store, run_heads)) or (pre_commit_check is not None and not pre_commit_check()):
                self.store.conn.execute("DELETE FROM idempotency WHERE run_id=? AND op_id=? AND response_json IS NULL", (self.run_id, call_op))
                return None, True
            for oname, mtype, otype, oref_tag, prep, extra_parent, reuse_meta in items:
                new_art = self.artifacts.register_prepared(self.run_id, prep, media_type=mtype, object_type=otype, origin_ref=oref_tag)
                new_outputs[oname] = new_art.ref
                pedges = [*cur_parents, *([dict(extra_parent)] if extra_parent else ())]
                if pedges:
                    self.store.append(self.run_id, "source.derived", "engine", {"origin_run": self.run_id, "ref": new_art.ref, "parent_edges": pedges}, subject_id=new_art.ref)
                self.store.append(
                    self.run_id, "job.reused", "engine",
                    {"capability_version": call.capability_version, "science_key": call.science_key, "output_name": oname, "ref": new_art.ref, **reuse_meta},
                    subject_id=new_art.ref,
                )
            out_res = {
                "kind": "job", "method": spec.method_id, "job_id": None, "op_id": call_op,
                "status": "SUCCEEDED", "reused": True, "validity": "VALID",
                "science_key": call.science_key, "env_python": call.env_python,
                "outputs": new_outputs, **extra_res,
            }
            mat_paths = self._materialize_job_outputs(f"reused_{call.science_key[:12]}", new_outputs, run_id=self.run_id)
            if mat_paths:
                out_res["output_paths"] = mat_paths
            self.store.complete_idempotent(self.run_id, call_op, out_res)
            return out_res, False

    def _check_replay_validity(self, aref: Any, extra_edges: Sequence[Mapping[str, Any]] = ()) -> str:
        if not aref:
            return "UNASSESSED"
        self.artifacts.verify(str(aref), run_id=self.run_id)
        return resolve_validity(self.store, self.artifacts, [self.run_id], [{"origin_run": self.run_id, "ref": str(aref)}, *extra_edges])[0]

    def _is_partial_batch_outputs(self, outputs_map: Mapping[str, Any], *, run_id: str) -> bool:
        return is_partial_outputs(self.artifacts, outputs_map, run_id=run_id)

    def _global_cache_dir(self) -> Path | None:
        if raw := os.environ.get("GX_GLOBAL_CACHE"):
            return Path(raw).expanduser().resolve()
        mdir = station_memory_dir()
        return (mdir / "cache") if mdir is not None else None

    def _requeue_if_unlaunched(self, job_id: str) -> None:
        """Restore retryable CREATED state when Stage 0 moved CREATED->SUBMITTING before transient GPU denial (no PID spawned)."""
        with self.store.tx():
            row = self.store.conn.execute("SELECT status, exec_json FROM jobs WHERE job_id=? AND run_id=?", (job_id, self.run_id)).fetchone()
            ex = strict_json_loads(row["exec_json"], require_object=True) if (row and row["exec_json"]) else {}
            if row and str(row["status"]) == "SUBMITTING" and not ex.get("pid") and not ex.get("cancel_requested"):
                self.store.conn.execute("UPDATE jobs SET status='CREATED' WHERE job_id=? AND run_id=? AND status='SUBMITTING'", (job_id, self.run_id))

    def _attach_item_cache_origins(self, job_id: str, *, run_id: str | None = None) -> bool:
        """Bind item-level cache origins in summary.json into O(N+M) R15 lineage; returns True only on verified clean/committed state."""
        target_run = run_id or self.run_id
        k_done = (target_run, job_id)
        if k_done in self._item_origin_jobs:
            return True
        row = self.store.conn.execute("SELECT status, completion_ref FROM jobs WHERE job_id=? AND run_id=?", (job_id, target_run)).fetchone()
        if not row or row["status"] != "SUCCEEDED" or not row["completion_ref"]:
            return False
        try:
            omap = (self.artifacts.read_json(str(row["completion_ref"]), run_id=target_run) or {}).get("outputs") or {}
            s_ref = (omap.get("summary.json") or {}).get("artifact_ref") if isinstance(omap, Mapping) else None
            sdoc = self.artifacts.read_json(str(s_ref), run_id=target_run) if s_ref else None
        except Exception:
            return False
        if not isinstance(sdoc, Mapping):
            self._item_origin_jobs.add(k_done)
            return True
        ic_st, origins = validate_item_cache_origins(sdoc)
        if ic_st == "corrupt":
            return False
        if ic_st == "clean" or not origins:
            self._item_origin_jobs.add(k_done)
            return True
        cur_db, hub_ref = str(self.store.path.resolve()), f"item_origins:{job_id}"
        for orig in origins:
            if str(Path(str(orig["source_db"])).resolve()) == cur_db:
                if str(orig["source_run"]) == target_run and str(orig["source_job"]) == job_id:
                    return False
                if not _verify_local_producer_job(self.store, self.artifacts, str(orig["source_run"]), str(orig["source_job"])):
                    return False
        try:
            with self.store.tx():
                if not self.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind IN ('job.reused','source.derived') AND actor='engine' AND payload_json LIKE ? LIMIT 1", (target_run, f'%"item_cache_job":"{job_id}"%')).fetchone():
                    local_edges = []
                    for orig in origins:
                        if str(Path(str(orig["source_db"])).resolve()) == cur_db:
                            local_edges.append({"origin_run": str(orig["source_run"]), "role": "item_cache", "ref": f"job:{orig['source_job']}"})
                        else:
                            self.store.append(target_run, "job.reused", "engine", {"reused_from_global_cache": True, "item_cache_job": job_id, "ref": hub_ref, "origin_meta": {**dict(orig), "source_kind": "item_cache"}}, subject_id=hub_ref)
                    if local_edges:
                        self.store.append(target_run, "source.derived", "engine", {"origin_run": target_run, "item_cache_job": job_id, "ref": hub_ref, "parent_edges": local_edges}, subject_id=hub_ref)
                    for ent in (omap.values() if isinstance(omap, Mapping) else ()):
                        if isinstance(ent, Mapping) and (oref := str(ent.get("artifact_ref") or "")):
                            self.store.append(target_run, "source.derived", "engine", {"origin_run": target_run, "item_cache_job": job_id, "ref": oref, "parent_edges": [{"origin_run": target_run, "role": "item_cache_group", "ref": hub_ref}]}, subject_id=oref)
            self._item_origin_jobs.add(k_done)
            return True
        except Exception:
            return False

    def _publish_job_cache_from_db(self, job_id: str) -> None:
        """Unified sync+async write-through to GX_GLOBAL_CACHE for any newly SUCCEEDED deterministic reusable job."""
        if job_id in self._published_cache_jobs or self._global_cache_dir() is None:
            return
        row = self.store.conn.execute(
            "SELECT status, science_key, admission_ref, completion_ref, exec_json FROM jobs WHERE job_id=? AND run_id=?",
            (job_id, self.run_id),
        ).fetchone()
        if not row or row["status"] != "SUCCEEDED" or not row["completion_ref"] or not row["admission_ref"]:
            return
        if not self._attach_item_cache_origins(job_id):
            return
        try:
            adm = self.artifacts.read_json(str(row["admission_ref"]), run_id=self.run_id)
            comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=self.run_id)
            exec_doc = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
        except Exception:
            return
        if not isinstance(adm, Mapping) or not isinstance(comp, Mapping):
            return
        cap = str(adm.get("capability_version") or "")
        if adm.get("verifier") or exec_doc.get("reusable") is False:
            self._published_cache_jobs.add(job_id)
            return
        if job_id not in self._reusable_job_ids and exec_doc.get("reusable") is not True:
            spec = self.catalog.resolve_method(cap, work_dir=self.work_dir)
            if spec is None or spec.reusable is not True:
                self._published_cache_jobs.add(job_id)
                return
        omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
        if not omap or self._is_partial_batch_outputs(omap, run_id=self.run_id):
            self._published_cache_jobs.add(job_id)
            return
        # Enforce live R15 non-retraction BEFORE publishing to global/station cache (closes P0-08!)
        chk_edges = [
            {"origin_run": self.run_id, "ref": str(inp["artifact_ref"])}
            for inp in (adm.get("inputs") or ()) if isinstance(inp, Mapping) and inp.get("artifact_ref")
        ] + [
            {"origin_run": self.run_id, "ref": str(ent["artifact_ref"])}
            for ent in omap.values() if isinstance(ent, Mapping) and ent.get("artifact_ref")
        ]
        if chk_edges and resolve_validity(self.store, self.artifacts, [self.run_id], chk_edges)[0] != "VALID":
            self._published_cache_jobs.add(job_id)
            return
        cdir = self._global_cache_dir()
        if cdir is None:
            return
        try:
            blobs_d, idx_d = cdir / "blobs", cdir / "index"
            blobs_d.mkdir(parents=True, exist_ok=True)
            idx_d.mkdir(parents=True, exist_ok=True)
            entries: dict[str, dict[str, Any]] = {}
            src_out_refs: dict[str, str] = {}
            for oname, ent in sorted(omap.items()):
                oref = ent.get("artifact_ref") if isinstance(ent, Mapping) else None
                if not oref:
                    return
                art = self.artifacts.verify(str(oref), run_id=self.run_id)
                dst_p = blobs_d / art.sha256[:2] / art.sha256
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                if not dst_p.is_file():
                    tmp_p = dst_p.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
                    shutil.copy2(self.artifacts.blob_path(art.ref, run_id=self.run_id), tmp_p)
                    os.replace(tmp_p, dst_p)
                entries[str(oname)] = {"sha256": art.sha256, "bytes": art.bytes, "media_type": art.media_type, "object_type": art.object_type}
                src_out_refs[str(oname)] = str(oref)
            meta = {
                "schema": "gx.global_cache_entry/1", "science_key": str(row["science_key"]),
                "capability_version": cap, "package_sha": adm.get("package_sha"), "env_python": adm.get("env_python"),
                "argv_template": list(adm.get("argv_template") or ()), "effective_seeds": adm.get("effective_seeds"),
                "source_db": str(self.store.path.resolve()), "source_run": self.run_id, "source_job": job_id,
                "source_output_refs": src_out_refs, "outputs": entries,
            }
            idx_p = idx_d / f"{row['science_key']}.json"
            tmp_i = idx_p.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
            tmp_i.write_text(strict_json_dumps(meta), encoding="utf-8")
            os.replace(tmp_i, idx_p)
            self._published_cache_jobs.add(job_id)
        except Exception:
            pass

    def _is_transient_gpu_denial(self, rule: str) -> bool:
        if rule not in _TRANSIENT_QUEUE_RULES:
            return False
        if rule != "gpu_declared_vram_exceeded":
            return True
        # Only queue declared-VRAM denials when active GPU holders exist; permanently oversized jobs fail fast!
        alloc = getattr(self.engine, "gpu_allocator", None)
        if alloc is None or not hasattr(alloc, "list_slots"):
            return True
        try:
            return bool(alloc.list_slots())
        except Exception:
            return True

    def _collect_ws_siblings(self, spec: MethodSpec, *, in_list: Sequence[Mapping[str, Any]], seat_id: str, op_id: str | None) -> list[tuple[str, str, str]]:
        """Collect bounded direct workspace siblings for zero-input plain scripts (preserves selective R15 & op_id replay)."""
        if in_list or spec.source_mode != "script" or spec.entry_script is None:
            return []
        ep = spec.entry_script.resolve()
        if not ep.is_relative_to(self.work_dir) or spec.method_id != ep.name:
            return []
        entry_sha = hashlib.sha256(spec.entry_bytes if spec.entry_bytes is not None else ep.read_bytes()).hexdigest()
        # Preserve idempotent replay for existing op_id when entry bytes are unchanged!
        if op_id:
            jrow = self.store.conn.execute(
                "SELECT admission_ref FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1",
                (self.run_id, op_id),
            ).fetchone()
            if jrow and jrow["admission_ref"]:
                try:
                    padm = self.artifacts.read_json(str(jrow["admission_ref"]), run_id=self.run_id)
                    inps = padm.get("inputs") or ()
                    map_e = next((x for x in inps if isinstance(x, Mapping) and x.get("role") == "_gx_ws_map"), None)
                    ent_e = next((x for x in inps if isinstance(x, Mapping) and x.get("role") == "_gx_ws_entry"), None)
                    if map_e and ent_e and str(ent_e.get("sha256") or "") == entry_sha:
                        wdoc = self.artifacts.read_json(str(map_e["artifact_ref"]), run_id=self.run_id)
                        by_idx = {i: x for i, x in enumerate(inps) if isinstance(x, Mapping)}
                        prior_sibs: list[tuple[str, str, str]] = []
                        for f in wdoc.get("files") or ():
                            ie = by_idx.get(int(f["edge_index"]))
                            if ie and ie.get("role") == "_gx_ws_in":
                                prior_sibs.append((str(f["path"]), str(ie["artifact_ref"]), str(ie["sha256"])))
                        return prior_sibs
                except Exception:
                    pass
        sdir = ep.parent
        root_excluded = {ep.name, "out", "results", "work_runs", "jobs", "objects"}
        any_depth_excluded = {"__pycache__"}
        local_dep_rels = set(spec.local_deps.keys())
        cands: list[tuple[str, Path]] = []
        total_bytes = 0

        def _walk_ws(cur: Path, depth: int) -> None:
            nonlocal total_bytes
            for p in sorted(cur.iterdir(), key=lambda x: x.name):
                if p.name.startswith(".") or p.is_symlink():
                    continue
                rel_p = p.relative_to(sdir).as_posix()
                if p.name in any_depth_excluded or (depth == 0 and p.name in root_excluded) or rel_p in local_dep_rels:
                    continue
                if p.is_dir():
                    if depth < 6:
                        _walk_ws(p, depth + 1)
                    continue
                if not p.is_file():
                    continue
                st = p.stat()
                if st.st_size > WS_MAX_FILE_BYTES:
                    raise SchemaInvalid(f"workspace file {rel_p!r} ({st.st_size} B) exceeds {WS_MAX_FILE_BYTES} B inline snapshot cap; pass explicit inputs or a gx.dataset_manifest/1 ref")
                total_bytes += st.st_size
                if total_bytes > WS_MAX_TOTAL_BYTES or len(cands) + 1 > WS_MAX_ENTRIES:
                    raise SchemaInvalid(f"workspace directory exceeds bounded inline snapshot limit ({WS_MAX_ENTRIES} files / {WS_MAX_TOTAL_BYTES} B); pass explicit inputs=[...] to scope this job")
                cands.append((rel_p, p))

        _walk_ws(sdir, 0)
        resolved: list[tuple[str, str, str]] = []
        for rel_p, p in cands:
            tracked_ed, track_warn = self._resolve_exec_input_edge(str(p))
            if tracked_ed is not None and tracked_ed.get("ref"):
                art = self.artifacts.describe(self._link_if_ancestor(str(tracked_ed["ref"])), run_id=self.run_id)
            elif track_warn and track_warn.startswith(("ambiguous ", "tampered ")):
                raise SchemaInvalid(track_warn)
            else:
                from .catalog import _seal_or_reuse_internal
                art = _seal_or_reuse_internal(self.store, self.artifacts, self.run_id, p.read_bytes(), media_type=_guess_media_type(p), object_type="gx.workspace_file/1", origin_ref=f"ws_file:{rel_p}")
            resolved.append((rel_p, art.ref, art.sha256))
        return resolved

    def _has_waiting_gpu_gang_job(self, *, exclude_job_id: str | None = None) -> bool:
        for r in self.store.conn.execute("SELECT job_id, resources_json FROM jobs WHERE run_id=? AND status='CREATED'", (self.run_id,)).fetchall():
            if exclude_job_id and str(r["job_id"]) == exclude_job_id:
                continue
            res = strict_json_loads(r["resources_json"], require_object=True) if r["resources_json"] else {}
            gres = res.get("gpu")
            if isinstance(gres, Mapping) and int(gres.get("count") or 1) > 1:
                return True
        return False

    def _finalize_pending_work_execs(self, *, hold_lock: bool = True, target_job_id: str | None = None) -> dict[str, Any] | None:
        target_res: dict[str, Any] | None = None
        for wr in self.store.conn.execute(
            "SELECT j.job_id FROM jobs j WHERE j.run_id=? AND j.status IN ('SUCCEEDED','FAILED','CANCELLED','OUTCOME_UNKNOWN') AND j.exec_json LIKE '%\"work_exec\":true%' AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=j.run_id AND e.kind='exec.completed' AND e.subject_id=j.job_id) ORDER BY j.rowid ASC",
            (self.run_id,),
        ).fetchall():
            jid_w = str(wr["job_id"])
            if jid_w in self._finalized_work_execs:
                continue
            try:
                rep_w = self._finalize_compute_exec(jid_w, hold_lock=hold_lock)
                if jid_w == target_job_id:
                    target_res = rep_w
            except Exception:
                if jid_w == target_job_id:
                    raise
        return target_res

    def _reconcile_and_pump(self, *, finalize_work_execs: bool = True) -> list[str]:
        """Reconcile finished jobs, materialize results/<job_id>/ immediately, publish cache, and pump queue."""
        has_inflight = self.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND (status IN ('CREATED','SUBMITTING','RUNNING') OR (status='OUTCOME_UNKNOWN' AND completion_ref IS NULL)) LIMIT 1",
            (self.run_id,),
        ).fetchone() is not None
        if has_inflight:
            try:
                self.engine.reconcile(run_id=self.run_id)
            except Exception:
                pass
        if finalize_work_execs:
            self._finalize_pending_work_execs(hold_lock=True)
            sh_dir = self.work_dir / ".gx_exec_jobs"
            if sh_dir.is_dir():
                for sf in sh_dir.glob("gxj_sh_*.json"):
                    self._poll_detached_shell(sf.stem)
        succ_rows = self.store.conn.execute(
            "SELECT job_id, completion_ref FROM jobs WHERE run_id=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL",
            (self.run_id,),
        ).fetchall()
        for r in succ_rows:
            jid_ok = str(r["job_id"])
            if jid_ok not in self._materialized_jobs and self._materialize_attempts.get(jid_ok, 0) < 3:
                self._materialize_attempts[jid_ok] = self._materialize_attempts.get(jid_ok, 0) + 1
                try:
                    comp_doc = self.artifacts.read_json(str(r["completion_ref"]), run_id=self.run_id)
                    omap = comp_doc.get("outputs") if isinstance(comp_doc.get("outputs"), Mapping) else {}
                    expected_keys = [str(k) for k, v in omap.items() if isinstance(v, Mapping) and v.get("artifact_ref")]
                    mat_paths = self._materialize_job_outputs(jid_ok, omap, run_id=self.run_id) if omap else {}
                    res_dir_ok = (self.work_dir / "results" / jid_ok).resolve()
                    if all(
                        k in mat_paths
                        and Path(mat_paths[k]).resolve().is_relative_to(res_dir_ok)
                        and Path(mat_paths[k]).is_file()
                        for k in expected_keys
                    ):
                        self._materialized_jobs.add(jid_ok)
                except Exception:
                    pass
            self._attach_item_cache_origins(jid_ok)
            if self._global_cache_dir() is not None:
                self._publish_job_cache_from_db(jid_ok)
        launched: list[str] = []
        queued_rows = self.store.conn.execute("SELECT job_id, resources_json FROM jobs WHERE run_id=? AND status='CREATED' ORDER BY rowid ASC", (self.run_id,)).fetchall()
        free_uuids: set[str] | None = None
        reserved_gang = 0
        reserved_uuids: set[str] = set()
        alloc = getattr(self.engine, "gpu_allocator", None)
        if alloc is not None and any((strict_json_loads(r["resources_json"], require_object=True) if r["resources_json"] else {}).get("gpu") is not None for r in queued_rows):
            try:
                probe_fn = getattr(alloc, "_device_probe", None)
                devs = list((probe_fn(1.5) if callable(probe_fn) else {}).get("devices") or ())
                all_held = {s["uuid"] for s in alloc.list_slots()}
                free_uuids = {str(d["uuid"]) for d in devs if d.get("uuid") and str(d["uuid"]) not in all_held}
            except Exception:
                free_uuids = None
        for r in queued_rows:
            jid = str(r["job_id"])
            try:
                res = strict_json_loads(r["resources_json"], require_object=True) if r["resources_json"] else {}
                g_res = res.get("gpu")
                need_g = max(1, int(g_res.get("count") or 1)) if isinstance(g_res, Mapping) else 0
                exp_gpu = (res.get("guard_policy") or {}).get("expected_gpu")
                pinned_u = {u.strip() for u in str(exp_gpu.get("uuid") or "").split(",") if u.strip()} if isinstance(exp_gpu, Mapping) else set()
                if need_g > 0 and free_uuids is not None:
                    avail_unreserved = free_uuids - reserved_uuids
                    if pinned_u:
                        if (pinned_u & reserved_uuids) or (reserved_gang > 0 and len(avail_unreserved - pinned_u) < reserved_gang):
                            continue
                    elif reserved_gang > 0 and (len(avail_unreserved) - reserved_gang) < need_g:
                        continue
                    elif reserved_uuids and len(avail_unreserved) < need_g:
                        continue
                launch_gopts = {"exclude_uuids": sorted(reserved_uuids)} if (need_g > 0 and reserved_uuids and not pinned_u) else None
                if launch_gopts:
                    self._launch_with_cpu_spread(jid, int(res.get("cpu_threads") or 1), gpu_opts=launch_gopts)
                else:
                    self._launch_with_cpu_spread(jid, int(res.get("cpu_threads") or 1))
                launched.append(jid)
                if need_g > 0 and free_uuids is not None and alloc is not None:
                    for sl in alloc.slots_for_job(jid):
                        free_uuids.discard(str(sl["uuid"]))
            except ResourceDenied as exc:
                rule = str((exc.details or {}).get("rule") or "")
                self._requeue_if_unlaunched(jid)
                if not self._is_transient_gpu_denial(rule):
                    try:
                        self.engine.cancel(jid, reason=f"resource_denied:{rule or 'permanent'}")
                    except Exception:
                        pass
                elif pinned_u:
                    reserved_uuids.update(pinned_u)
                elif need_g > 1:
                    reserved_gang += need_g
            except Exception:
                continue
        return launched

    def _mcp_wait_slice(self) -> float:
        try:
            v = float(os.environ.get("GX_MCP_WAIT_SLICE_SECONDS") or MCP_SAFE_WAIT_SLICE_SECONDS)
            return max(1.0, min(MCP_SAFE_WAIT_SLICE_SECONDS, v))
        except Exception:
            return MCP_SAFE_WAIT_SLICE_SECONDS

    def _wait_for_targets(
        self, *, job_ids: Sequence[str], seat_ids: Sequence[str], mode: str = "any", timeout_seconds: float = 120.0,
        caller_seat: str = "lead",
    ) -> dict[str, Any]:
        """Zero-token-burn selective barrier with MCP-safe <=150s slicing (never kills or limits background jobs)."""
        deadline = time.monotonic() + max(1.0, min(self._mcp_wait_slice(), float(timeout_seconds)))
        term_states = {"SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN"}
        start_pi_eid = int((self.store.conn.execute("SELECT COALESCE(MAX(event_id), 0) AS mx FROM events WHERE run_id=?", (self.run_id,)).fetchone() or {"mx": 0})["mx"])
        self._sync_seats()
        jlist = [str(x).strip() for x in job_ids if x is not None and str(x).strip()]
        slist = [str(x).strip() for x in seat_ids if x is not None and str(x).strip()]
        if not (jlist or slist):
            if caller_seat == "lead":
                jlist = [
                    str(r["job_id"])
                    for r in self.store.conn.execute(
                        "SELECT job_id FROM jobs WHERE run_id=? AND (status IN ('CREATED', 'SUBMITTING', 'RUNNING') OR (status='OUTCOME_UNKNOWN' AND completion_ref IS NULL))",
                        (self.run_id,),
                    ).fetchall()
                ]
                sh_dir = self.work_dir / ".gx_exec_jobs"
                if sh_dir.is_dir():
                    for sf in sh_dir.glob("gxj_sh_*.json"):
                        if (sh_s := self._poll_detached_shell(sf.stem)) and sh_s.get("status") == "RUNNING":
                            jlist.append(sf.stem)
            slist = [
                sid for sid, info in self._seats.items()
                if sid != caller_seat and info.get("parent") == caller_seat and info.get("background") and info.get("completed_event_id") is None
            ]
        frozen_oe = {sid: int((self._seats.get(sid) or {}).get("opened_event_id") or 0) for sid in slist}
        seat_errs: dict[str, str] = {}
        my_pid = os.getpid()
        for sid in slist:
            inf = self._seats.get(sid)
            if sid == caller_seat:
                seat_errs[sid] = "cannot_wait_self"
            elif inf is None:
                seat_errs[sid] = "unknown_seat"
            elif caller_seat != "lead" and inf.get("parent") != caller_seat:
                seat_errs[sid] = "not_child_seat"
            elif inf.get("completed_event_id") is None and not inf.get("background"):
                seat_errs[sid] = "seat_not_dispatched"
            elif inf.get("completed_event_id") is None and inf.get("bg_mode") == "thread" and inf.get("owner_pid") and int(inf["owner_pid"]) != my_pid:
                seat_errs[sid] = "background_thread_lost"
        sleep_s, woke, s_done, pi_msgs = 0.25, "still_running", {}, []
        while True:
            self._reconcile_and_pump()
            self._sync_seats()
            j_done: dict[str, str] = {}
            for jid in jlist:
                if (sh_s := self._poll_detached_shell(jid)) is not None:
                    j_done[jid] = "FAILED" if str(sh_s["status"]) == "OUTCOME_UNKNOWN" else str(sh_s["status"])
                elif (jr := self.store.conn.execute("SELECT status, completion_ref FROM jobs WHERE job_id=? AND run_id=?", (jid, self.run_id)).fetchone()):
                    st_j = str(jr["status"])
                    j_done[jid] = "FAILED" if (st_j == "OUTCOME_UNKNOWN" and jr["completion_ref"] is not None) else st_j
                else:
                    j_done[jid] = "UNKNOWN"
            s_done = {}
            for sid in slist:
                if sid in seat_errs:
                    s_done[sid] = None
                    continue
                min_eid = frozen_oe.get(sid, 0)
                s_rows = self.store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id=? AND event_id>? ORDER BY event_id DESC", (self.run_id, sid, min_eid)).fetchall()
                s_done[sid] = next((sp for sr in s_rows for sp in (strict_json_loads(sr["payload_json"], require_object=True),) if sp.get("opened_event_id") is None or min_eid <= 0 or int(sp["opened_event_id"]) == min_eid), None)
            pi_msgs = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id, after_event_id=start_pi_eid)
                if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or "").lower() == "pi"
                and (caller_seat == "lead" or str(ev["payload"].get("to") or "").strip().lower() in (caller_seat.lower(), "all"))
            ]
            done_flags = [st in term_states for st in j_done.values()] + [(val is not None or sid in seat_errs) for sid, val in s_done.items()]
            if pi_msgs:
                woke = "pi_steer"
                break
            if not done_flags:
                woke = "nothing_pending"
                break
            if (mode == "all" and all(done_flags)) or (mode != "all" and any(done_flags)):
                woke = "completed"
                break
            if (rem := deadline - time.monotonic()) <= 0:
                break
            time.sleep(min(sleep_s, rem))
            sleep_s = min(1.5, sleep_s * 1.4)
        jobs_out: dict[str, Any] = {}
        for jid in jlist:
            if (sh_s := self._poll_detached_shell(jid)) is not None:
                jobs_out[jid] = sh_s
            elif self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (jid, self.run_id)).fetchone():
                jobs_out[jid] = self.format_job_summary(jid, materialize=(caller_seat == "lead"))
            else:
                jobs_out[jid] = {"status": "UNKNOWN", "error": "unknown_job"}
        seats_out: dict[str, Any] = {}
        for sid in slist:
            if sid in seat_errs:
                seats_out[sid] = {"completed": False, "completion": None, "messages": [], "error": seat_errs[sid]}
                continue
            oe_s, comp_s = frozen_oe.get(sid, 0), s_done.get(sid)
            msgs_s = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id, after_event_id=oe_s)
                if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or "") == sid and (ev["payload"].get("opened_event_id") is None or oe_s <= 0 or int(ev["payload"]["opened_event_id"]) == oe_s)
            ][-5:]
            seats_out[sid] = {
                "completed": comp_s is not None, "completion": comp_s, "messages": msgs_s,
                **({k: comp_s[k] for k in ("blind", "returncode", "error", "exit_checkpoint", "changed_files") if k in comp_s and comp_s[k] is not None} if isinstance(comp_s, Mapping) else {}),
            }
        return {"kind": "wait", "mode": mode, "woke_reason": woke, "jobs": jobs_out, "seats": seats_out, "pi_messages": pi_msgs}

    def _try_global_cache_reuse(self, *, spec: MethodSpec, call: Any, in_list: Sequence[Mapping[str, Any]], call_op: str, req_sha: str) -> dict[str, Any] | None:
        """Read-through station-wide cross-project cache reuse using unified fail-closed verify_external_origin_live."""
        cdir = self._global_cache_dir()
        if cdir is None or call.verifier:
            return None
        idx_p = cdir / "index" / f"{call.science_key}.json"
        if not idx_p.is_file():
            return None
        try:
            meta = strict_json_loads(idx_p.read_bytes(), require_object=True)
        except Exception:
            return None
        if meta.get("science_key") != call.science_key or not self._matches_cached_admission(meta, call, full=False):
            return None
        src_run, src_job = meta.get("source_run"), meta.get("source_job")
        if not (meta.get("source_db") and src_run and src_job):
            return None
        if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND job_id=? LIMIT 1", (str(src_run), str(src_job))).fetchone() is not None:
            return None
        est, _, ext_heads = verify_external_origin_live(meta, require_job=True)
        if est != "VALID":
            return None
        outs_meta = meta.get("outputs")
        if not isinstance(outs_meta, Mapping) or not outs_meta:
            return None
        ek_src = f"ext:{Path(str(meta['source_db'])).resolve()}::{src_run}"
        src_hd = ext_heads.get(f"{ek_src}::{src_job}", ext_heads.get(ek_src))
        origin_meta = {
            "source_db": meta.get("source_db"), "source_run": src_run, "source_job": src_job,
            "science_key": meta.get("science_key"), "outputs": dict(outs_meta),
            **({"source_head": int(src_hd)} if src_hd is not None else {}),
            **({"ext_heads": {k: int(v) for k, v in ext_heads.items()}} if ext_heads else {}),
        }
        if "results.jsonl" in outs_meta and "summary.json" not in outs_meta:
            return None
        items_to_commit = []
        for oname, om in sorted(outs_meta.items()):
            if not isinstance(om, Mapping) or not om.get("sha256"):
                return None
            bp = cdir / "blobs" / str(om["sha256"])[:2] / str(om["sha256"])
            if not bp.is_file() or is_partial_output_file(str(oname), bp):
                return None
            h_blob = hashlib.sha256()
            with bp.open("rb") as bfh:
                while bch := bfh.read(1 << 20):
                    h_blob.update(bch)
            if h_blob.hexdigest() != str(om["sha256"]):
                return None
            items_to_commit.append((
                str(oname), str(om.get("media_type") or "application/octet-stream"),
                str(om.get("object_type") or "gx.cached_output/1"),
                f"reused:global_cache:{call.science_key[:16]}:{oname}", self.artifacts.prepare_file(bp), None,
                {"reused_from_global_cache": True, "source_run": src_run, "origin_meta": origin_meta},
            ))
        cur_parents = [{"origin_run": self.run_id, "role": e.get("role"), "ref": str(e["ref"])} for e in in_list if e.get("ref")]
        comb_heads: dict[str, int] = dict(ext_heads)
        if cur_parents:
            rstat, _, graph = resolve_validity(self.store, self.artifacts, [self.run_id], cur_parents)
            if rstat != "VALID":
                return None
            comb_heads.update(graph["run_heads"])
        return self._commit_reused_outputs(spec=spec, call=call, in_list=in_list, call_op=call_op, req_sha=req_sha, items=items_to_commit, extra_res={"reused_from_global_cache": True}, run_heads=comb_heads, pre_commit_check=lambda: verify_external_origin_live(meta, require_job=True)[0] == "VALID")[0]

    def _ensure_method_hot_weights(self, spec: MethodSpec, call: Any) -> dict[str, Any] | None:
        if os.environ.get("GX_HOT_WEIGHTS") == "0" or not (call.resolved and call.resolved.gpu):
            return None
        st_home = (os.environ.get("GX_STATION_HOME") or "").strip()
        hw_cfg = (spec.method_card or {}).get("hot_weights") if isinstance(spec.method_card, Mapping) else None
        if not st_home or not isinstance(hw_cfg, Mapping) or not hw_cfg.get("handler"):
            return None
        trusted = (Path(__file__).resolve().parents[2] / "gx_libs" / "methods").resolve()
        if not (spec.entry_script and Path(spec.entry_script).resolve().is_relative_to(trusted)):
            return None
        try:
            from gx_libs.services.hot_weights import ensure_method_hot_weights
            return ensure_method_hot_weights(station_home=st_home, hw_cfg=hw_cfg, method_id=spec.method_id, worker_gpu_mib=int((call.resolved.gpu or {}).get("memory_mib") or 10240), gpu_allocator=getattr(self.engine, "gpu_allocator", None), python_exe=str(call.env_python or sys.executable))
        except Exception:
            return None

    # ------------------------------------------------------------ 4. gx_run
    def gx_run(
        self, method: str, *, inputs: Sequence[Mapping[str, Any]] | None = None, params: Mapping[str, Any] | None = None,
        ops: Mapping[str, Any] | None = None, op_id: str | None = None, wait: bool = True, seat_id: str = "lead", issue: str = "default",
    ) -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            raise ScopeDenied("blind=True seat cannot dispatch project-scoped gx_run; use gx_exec on local bundle")

        in_list = self._resolve_input_edges(inputs, seat_id=seat_id, op_id=op_id)
        p_dict = dict(params or {})
        ops_dict = dict(ops or {})

        # 0. Built-in wait & cancel via existing gx_run (zero extra tools!)
        if method in ("wait", "wait_jobs"):
            return self._wait_for_targets(
                job_ids=list(p_dict.get("job_ids") or ([p_dict["job_id"]] if p_dict.get("job_id") else ())),
                seat_ids=list(p_dict.get("seat_ids") or ([p_dict["seat_id"]] if p_dict.get("seat_id") else ())),
                mode=str(p_dict.get("mode") or "any").strip().lower(),
                timeout_seconds=float(p_dict.get("timeout_seconds") or 120.0),
                caller_seat=seat_id,
            )
        if method in ("cancel", "cancel_job"):
            jid = str(p_dict.get("job_id") or ops_dict.get("job_id") or op_id or "").strip()
            if not jid:
                raise SchemaInvalid("cancel requires params.job_id")
            reason = str(p_dict.get("reason") or "cancelled_by_lead")
            if (sh_can := self._cancel_detached_shell(jid, reason=reason)) is not None:
                return sh_can
            done = self.engine.cancel(jid, owner="host", reason=reason)
            if wait and done["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                try:
                    done = self.engine.wait(jid, timeout_seconds=15.0)
                except Exception:
                    done = self.engine.get_job(jid)
            self._reconcile_and_pump()
            return {"kind": "cancel", "job_id": jid, "status": done["status"], "completion_ref": done.get("completion_ref"), "reason": reason}

        effective_seeds: list[int] | None = None
        is_heldout = "heldout_seeds" in p_dict
        if is_heldout:
            ho = parse_seeds(p_dict["heldout_seeds"])
            ov = sorted(set(parse_seeds(p_dict.get("search_seeds"))) & set(ho))
            if not ho or ov:
                raise SchemaInvalid(f"heldout_seeds must be non-empty and disjoint from search_seeds (overlap={ov})")
            effective_seeds = ho
        elif "seeds" in p_dict:
            effective_seeds = parse_seeds(p_dict["seeds"]) or None
        elif "seed" in p_dict and p_dict["seed"] is not None:
            effective_seeds = parse_seeds(p_dict["seed"])

        # 1. Registered Python callable / MCP tool (instant execution, auto-sealed + source.derived!)
        if (fn := self.catalog.get_callable(method)) is not None:
            if is_heldout and not getattr(fn, "_supports_heldout_seeds", False):
                raise SchemaInvalid(f"callable method {method!r} cannot enforce heldout_seeds={effective_seeds}")
            req_sha = canonical_sha256({"method": method, "inputs": in_list, "params": p_dict, "ops": ops_dict})
            parent_edges = [{"origin_run": self.run_id, "role": e.get("role"), "ref": art_in.ref, "sha256": art_in.sha256} for e in in_list for art_in in (self.artifacts.verify(str(e["ref"]), run_id=self.run_id),)]
            if op_id and (row := self.store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (self.run_id, op_id)).fetchone()) is not None:
                if row["request_sha"] != req_sha:
                    raise IdempotencyConflict(f"op_id {op_id!r} reused with different payload")
                if row["response_json"]:
                    cached_fn = strict_json_loads(row["response_json"], require_object=True)
                    return {**cached_fn, "validity": self._check_replay_validity(cached_fn.get("artifact_ref"), parent_edges)}
            result = fn(inputs=in_list, params=p_dict, ops=ops_dict)
            blob = self.artifacts.prepare_bytes(strict_json_dumps(result).encode("utf-8"))
            with self.store.tx():
                art_out = self.artifacts.register_prepared(self.run_id, blob, media_type="application/json", object_type="gx.tool_result/1", origin_ref=f"tool:{method}")
                if parent_edges:
                    self.store.append(self.run_id, "source.derived", seat_id, {"origin_run": self.run_id, "ref": art_out.ref, "parent_edges": parent_edges}, subject_id=art_out.ref)
                out = {"kind": "tool", "method": method, "artifact_ref": art_out.ref, "sha256": art_out.sha256, "result": result}
                if op_id:
                    self.store.conn.execute("INSERT OR REPLACE INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?, ?, ?, ?)", (self.run_id, op_id, req_sha, strict_json_dumps(out)))
            return out

        # 3. Unified MethodSpec resolution: ANY `.py` script in `work/` OR ANY installed/promoted method!
        raw_reuse = ops_dict.pop("reuse", None)
        if raw_reuse is None:
            want_reuse = os.environ.get("GX_AUTO_REUSE") == "1"
        elif isinstance(raw_reuse, bool):
            want_reuse = raw_reuse
        elif isinstance(raw_reuse, str) and raw_reuse.strip().lower() == "auto":
            want_reuse = True
        else:
            raise SchemaInvalid(f"ops.reuse must be a boolean or 'auto', got {raw_reuse!r}")
        if is_heldout:
            want_reuse = False

        res_pnames = [k for k in p_dict if not (is_heldout and k in ("heldout_seeds", "search_seeds"))]
        spec = self.catalog.resolve_method(method, work_dir=self.work_dir, input_roles=[str(e["role"]) for e in in_list], param_names=res_pnames)
        if spec is None:
            raise SchemaInvalid(f"unknown method or script: {method!r} (tip: pass a .py path in work/ or search via gx_find)")
        if is_heldout:
            decl_p = set(spec.parameter_defaults) | {tok for tok in spec.argv_template if "heldout_seeds" in tok or "search_seeds" in tok}
            for hk in ("heldout_seeds", "search_seeds"):
                if hk in p_dict and hk not in decl_p:
                    p_dict.pop(hk, None)
            known_sp = set(spec.parameter_defaults) | {pm for tok in spec.argv_template for pm in re.findall(r"\{param\.([a-zA-Z0-9_]+)\}", tok)}
            if not (known_sp & {"seed", "random_seed", "seeds", "model_seeds"}):
                src_t = (spec.entry_bytes or b"").decode("utf-8", errors="ignore") if spec.source_mode == "script" else ""
                m_flag = next((k for k, pat in (("seeds", r"--seeds(?![a-zA-Z0-9_-])"), ("model_seeds", r"--model[-_]seeds(?![a-zA-Z0-9_-])")) if re.search(pat, src_t)), None)
                s_flag = next((k for k, pat in (("seed", r"--seed(?![a-zA-Z0-9_-])"), ("random_seed", r"--random[-_]seed(?![a-zA-Z0-9_-])")) if re.search(pat, src_t)), None)
                if m_flag and spec.package_version == "local":
                    p_dict[m_flag] = ",".join(str(s) for s in ho)
                    spec = self.catalog.resolve_method(method, work_dir=self.work_dir, input_roles=[str(e["role"]) for e in in_list], param_names=[*res_pnames, m_flag]) or spec
                elif s_flag and spec.package_version == "local":
                    if len(ho) > 1:
                        raise SchemaInvalid(f"{spec.method_id} only supports a single scalar --{s_flag}; pass 1 heldout_seed per call (got {ho})")
                    p_dict[s_flag] = ho[0]
                    spec = self.catalog.resolve_method(method, work_dir=self.work_dir, input_roles=[str(e["role"]) for e in in_list], param_names=[*res_pnames, s_flag]) or spec

        if "timeout_seconds" in ops_dict and ops_dict.get("timeout_seconds") is None:
            ops_dict.pop("timeout_seconds", None)
        caller_explicit_wall = (ops_dict.get("wall_seconds") is not None) or ("timeout_seconds" in ops_dict)
        extra_exec: dict[str, Any] = {"reusable": False} if (is_heldout or spec.reusable == "item_only") else {}
        if spec.source_mode == "script" and spec.resources.get("wall_seconds") == 300:
            jprev = self.store.conn.execute("SELECT resources_json, exec_json FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1", (self.run_id, op_id)).fetchone() if op_id else None
            if jprev is not None:
                prev_ex = strict_json_loads(jprev["exec_json"], require_object=True) if jprev["exec_json"] else {}
                prev_res = strict_json_loads(jprev["resources_json"], require_object=True) if jprev["resources_json"] else {}
                prev_imp = prev_ex.get("implicit_wall_fit")
                if (prev_imp is True and caller_explicit_wall) or (prev_imp is False and not caller_explicit_wall):
                    raise IdempotencyConflict(f"op_id {op_id!r} wall_seconds override mode mismatch on replay")
                if not caller_explicit_wall:
                    if prev_imp is True and prev_ex.get("implicit_wall_fitted") is not None:
                        ops_dict["wall_seconds"] = int(prev_ex["implicit_wall_fitted"])
                    elif prev_imp is None and isinstance(prev_res.get("wall_seconds"), (int, float)) and int(prev_res["wall_seconds"]) != 300:
                        ops_dict["wall_seconds"] = int(prev_res["wall_seconds"])
            else:
                fitted_w = self._fit_implicit_wall(300, int(ops_dict.get("cpu_threads") or spec.resources.get("cpu_threads") or 1)) if not caller_explicit_wall else 300
                if not caller_explicit_wall and fitted_w < 300:
                    ops_dict["wall_seconds"] = fitted_w
                extra_exec.update({"implicit_wall_fit": not caller_explicit_wall, "implicit_wall_fitted": fitted_w if fitted_w < 300 else None})

        call_op = op_id or f"run:{spec.method_id}:{uuid.uuid4().hex[:12]}"
        ws_siblings = self._collect_ws_siblings(spec, in_list=in_list, seat_id=seat_id, op_id=call_op)
        call = spec.to_bound_call(
            run_id=self.run_id, op_id=call_op, edges=in_list, params=p_dict, ops=ops_dict or None,
            artifacts=self.artifacts, store=self.store, budget_ref=self.budget_ref,
            effective_seeds=effective_seeds, work_dir=self.work_dir, ws_siblings=ws_siblings,
            enforce_time_limits=caller_explicit_wall,
        )

        if is_heldout:
            call.launch_env["GX_HELDOUT_RUN"] = "1"
        if op_id:
            _, cached_replay = self._check_reuse_idempotency(call, in_list, call_op)
            if cached_replay is not None:
                return cached_replay
        # Opt-in cross-run & cross-project compute reuse (strictly skipped on exploratory/mutable dataset manifests!)
        from .catalog import validate_dataset_manifest
        has_untrusted_manifest = any(
            self.artifacts.describe(str(e["ref"]), run_id=self.run_id).object_type == "gx.dataset_manifest/1"
            and not validate_dataset_manifest(self.artifacts.read_bytes(str(e["ref"]), run_id=self.run_id))["trusted_reusable"]
            for e in in_list if e.get("ref")
        )
        if want_reuse and spec.reusable is True and not has_untrusted_manifest:
            if (reused_res := self._try_reuse(spec=spec, call=call, in_list=in_list, call_op=call_op)) is not None:
                return reused_res
        prior_job_row = self.store.conn.execute(
            "SELECT admission_ref FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1",
            (self.run_id, op_id),
        ).fetchone() if op_id else None
        if spec.reusable and (st_home := os.environ.get("GX_STATION_HOME")):
            gpu_alloc = getattr(self.engine, "gpu_allocator", None)
            gpu_db_env = str(gpu_alloc.path.resolve()) if (gpu_alloc is not None and getattr(gpu_alloc, "path", None)) else os.environ.get("GX_GPU_LOCK_DB")
            hw_info = None if prior_job_row is not None else self._ensure_method_hot_weights(spec, call)
            call.launch_env.update({
                "GX_STATION_HOME": str(Path(st_home).expanduser().resolve()),
                "GX_AUTO_REUSE": "1" if (want_reuse and not has_untrusted_manifest) else "0",
                "GX_SOURCE_DB": str(self.store.path.resolve()),
                "GX_SOURCE_RUN": self.run_id,
                **({"GX_GPU_LOCK_DB": gpu_db_env} if gpu_db_env else {}),
                **({"GX_HOT_WEIGHTS": str(os.environ["GX_HOT_WEIGHTS"])} if os.environ.get("GX_HOT_WEIGHTS") else {}),
                **({"GX_HOT_WEIGHTS_SOCKET": str(hw_info["socket"])} if (hw_info and hw_info.get("socket")) else {}),
                **({"GX_HOT_WEIGHTS_GPU_UUID": str(hw_info["gpu_uuid"])} if (hw_info and hw_info.get("gpu_uuid")) else {}),
                **({"GX_ITEM_CACHE": "0"} if (is_heldout or os.environ.get("GX_ITEM_CACHE") == "0") else ({"GX_ITEM_CACHE": str(os.environ["GX_ITEM_CACHE"])} if os.environ.get("GX_ITEM_CACHE") else {})),
            })
        elif is_heldout or os.environ.get("GX_ITEM_CACHE") == "0":
            call.launch_env["GX_ITEM_CACHE"] = "0"
        if prior_job_row is not None and prior_job_row["admission_ref"]:
            try:
                penv = (self.artifacts.read_json(str(prior_job_row["admission_ref"]), run_id=self.run_id) or {}).get("launch_env") or {}
                if isinstance(penv, Mapping) and _norm_launch_env(penv) == _norm_launch_env(call.launch_env):
                    for vk in _VOLATILE_ENV_KEYS:
                        call.launch_env.pop(vk, None)
                        if vk in penv:
                            call.launch_env[vk] = penv[vk]
            except Exception:
                pass

        job, queued_rule = self._submit_and_launch_job(call, reusable=bool(spec.reusable is True and not is_heldout), extra_exec=extra_exec or None)
        term_set = {"SUCCEEDED", "FAILED", "CANCELLED"}
        cur_status = "QUEUED" if queued_rule else job["status"]
        out: dict[str, Any] = {
            "kind": "job",
            "method": spec.method_id,
            "job_id": job["job_id"],
            "op_id": call_op,
            "status": cur_status,
            "results_dir": f"results/{job['job_id']}",
            "ready": cur_status in term_set,
            "science_key": call.science_key,
            "env_python": call.env_python or sys.executable,
            **({"queued_reason": queued_rule} if queued_rule else {}),
            **({"reused": False} if want_reuse else {}),
            **({"cpu_cores": list(job["exec"]["cpu_cores"])} if (job.get("exec") or {}).get("cpu_cores") else {}),
        }
        if not wait and not out["ready"]:
            out["wait_hint"] = f"gx_run('wait', params={{'job_ids': ['{job['job_id']}']}})"
        if wait:
            wait_cap = min(float(call.resolved.wall_seconds or 60) + 15.0, self._mcp_wait_slice()) if call.resolved.guard_policy.get("enforce_time_limits", True) else self._mcp_wait_slice()
            done = self._wait_job_slice(job["job_id"], wait_cap=wait_cap, queued_rule=queued_rule)
            out.update(self.format_job_summary(job["job_id"], materialize=True))
            out["method"] = spec.method_id
            out["ready"] = out["status"] in term_set
            if out["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
                out["still_running"] = True
                out["wait_hint"] = f"gx_run('wait', params={{'job_ids': ['{job['job_id']}']}})"
                out["hint"] = f"Job continues in background (MCP wait slice {int(wait_cap)}s); call gx_run('wait', params={{'job_ids': ['{job['job_id']}']}}). Outputs auto-materialize into results/{job['job_id']}/ on completion."
                return out
            jdir = Path((done.get("exec") or {}).get("job_dir") or "")
            for lf, key in (("stdout.log", "stdout_tail"), ("stderr.log", "stderr_tail")):
                if jdir.is_dir() and key not in out and (lp := jdir / lf).is_file() and (txt := lp.read_text(encoding="utf-8", errors="replace")[-2000:].strip()):
                    out[key] = txt
            if spec.source_mode == "script" and out["status"] == "SUCCEEDED" and not out.get("outputs"):
                out["hint"] = "Script produced 0 sealed outputs; write files into $GX_OUT_DIR (or --out) to seal and pass them downstream."
        return out

    def _checkpoint_dirs(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for rid in reversed([self.run_id, *self._ancestor_run_ids()]):
            for ev in scan_all_events(self.store, rid):
                p = ev.get("payload") or {}
                if ev["kind"] == "workspace.checkpoint" and p.get("checkpoint_id") and p.get("path"):
                    out[str(p["checkpoint_id"])] = Path(str(p["path"]))
                elif ev["kind"] == "subagent.completed" and p.get("exit_checkpoint") and p.get("exit_checkpoint_path"):
                    out[str(p["exit_checkpoint"])] = Path(str(p["exit_checkpoint_path"]))
        return out

    def _list_branches_and_checkpoints(self, kind_norm: str) -> dict[str, Any]:
        self._sync_seats()
        cps = [{"checkpoint_id": k, "path": str(v), "exists": v.is_dir()} for k, v in self._checkpoint_dirs().items()]
        branches = [
            {k: s.get(k) for k in ("seat_id", "kind", "work_dir", "base_checkpoint", "exit_checkpoint", "codex_thread_id") if s.get(k)}
            for sid, s in sorted(self._seats.items())
            if sid != "lead" and not s.get("blind") and (s.get("work_dir") or s.get("base_checkpoint") or s.get("codex_thread_id"))
        ]
        return {"kind": kind_norm, "checkpoints": cps, "branches": branches}

    # -------------------------------------------------------- 5. gx_delegate
    def gx_delegate(
        self, question: str, *, kind: str = "subagent", module_id: str | None = None, refs: Sequence[str] | None = None,
        blind: bool = False, background: bool = False, base: str | None = None, session: str | None = None,
        model: str | None = None, effort: str | None = None, gpus: int | None = None,
        seat_id: str = "lead", issue: str = "default",
    ) -> dict[str, Any]:
        parent = self._seat(seat_id)
        eff_blind = bool(blind or parent["blind"])
        if gpus is not None and (isinstance(gpus, bool) or not isinstance(gpus, int) or gpus < 0):
            raise SchemaInvalid(f"gpus must be a non-negative integer, got {gpus!r}")
        if eff_blind and (base or session or (gpus and gpus > 0)):
            raise ScopeDenied("blind=True seat cannot use workspace base, warm session resume/fork, or GPUs")
        ref_list = list(refs or ())
        if parent["blind"]:
            allowed = set(parent.get("allowed_refs") or ())
            if ref_list and not set(ref_list).issubset(allowed):
                raise ScopeDenied("blind seat cannot grant refs outside its own bundle")
            if not ref_list:
                ref_list = list(allowed)
        else:
            ref_list = [self._link_if_ancestor(str(r)) for r in ref_list]

        child_id = module_id if (kind == "module" and module_id) else f"{kind}_{uuid.uuid4().hex[:8]}"
        sandbox_info: dict[str, Any] | None = None
        if eff_blind:
            sandbox_info = self._get_blind_sandbox().provision(
                seat_id=child_id, run_id=self.run_id, artifacts=self.artifacts, refs=ref_list, question=question
            )

        ws_root = self.store.path.parent
        base_cp_id = session_mode = target_thread_id = target_seat_id = None
        base_cp_path = branch_work_dir = None
        if session and not eff_blind:
            s_mode, s_tgt = (str(session).strip().split(":", 1) + [""])[:2]
            s_mode = s_mode.strip().lower()
            if s_mode not in ("resume", "fork"):
                raise SchemaInvalid(f"session must be 'resume[:<seat>]' or 'fork:<seat>', got {session!r}")
            target_seat_id = s_tgt.strip() or (child_id if s_mode == "resume" else "")
            if not target_seat_id or target_seat_id not in self._seats or target_seat_id == "lead":
                raise SchemaInvalid(f"session target seat not found: {target_seat_id!r}")
            prev_info = self._seats[target_seat_id]
            if prev_info.get("blind"):
                raise ScopeDenied("cannot resume or fork a blind=True seat")
            if s_mode == "resume":
                if not base and prev_info.get("completed_event_id") is None:
                    raise SchemaInvalid(f"target seat {target_seat_id!r} is still running; wait or pass base='.' to fork")
                child_id = target_seat_id
            target_thread_id, session_mode = prev_info.get("codex_thread_id"), s_mode
            if s_mode == "resume" and not base and prev_info.get("work_dir") and Path(str(prev_info["work_dir"])).is_dir():
                branch_work_dir = Path(str(prev_info["work_dir"])).resolve()
                base_cp_id = prev_info.get("base_checkpoint")
                base_cp_path = self._checkpoint_dirs().get(str(base_cp_id)) if base_cp_id else None

        if base and not eff_blind:
            from .workspaces import fork_workspace, snapshot_workspace
            def _snap_dir(src_d: Path) -> tuple[str, Path]:
                snap = snapshot_workspace(src_d, ws_root / "workspaces")
                cid, cpath = str(snap["checkpoint_id"]), Path(str(snap["path"]))
                with self.store.tx():
                    self.store.append(self.run_id, "workspace.checkpoint", seat_id, {"checkpoint_id": cid, "path": str(cpath), "source_dir": str(src_d), "file_count": snap["file_count"]}, subject_id=cid)
                return cid, cpath
            b_str, cp_map = str(base).strip(), self._checkpoint_dirs()
            if b_str == ".":
                base_cp_id, base_cp_path = _snap_dir(self.work_dir)
            elif b_str in cp_map and cp_map[b_str].is_dir():
                base_cp_id, base_cp_path = b_str, cp_map[b_str]
            elif b_str in self._seats and not self._seats[b_str].get("blind"):
                s_src = self._seats[b_str]
                ecp = s_src.get("exit_checkpoint") or s_src.get("base_checkpoint")
                if ecp and str(ecp) in cp_map and cp_map[str(ecp)].is_dir():
                    base_cp_id, base_cp_path = str(ecp), cp_map[str(ecp)]
                elif s_src.get("work_dir") and Path(str(s_src["work_dir"])).is_dir():
                    base_cp_id, base_cp_path = _snap_dir(Path(str(s_src["work_dir"])))
                else:
                    raise SchemaInvalid(f"no recoverable checkpoint or workspace found for seat {b_str!r}")
            else:
                raise SchemaInvalid(f"unknown base checkpoint or seat: {base!r}")
            root_data = self.work_dir / "data"
            branch_work_dir = fork_workspace(base_cp_path, ws_root / "work_branches" / f"{child_id}_{uuid.uuid4().hex[:6]}", shared_data_dir=(root_data if root_data.is_dir() else None))
            if session_mode == "resume":
                session_mode = "fork"

        ev_kind = "module.opened" if kind == "module" else "subagent.spawned"
        eff_model, eff_effort, eff_gpus = (str(model).strip() if model else None), (str(effort).strip() if effort else None), (int(gpus) if (gpus is not None and gpus > 0) else 0)
        seat_gpu_lease: dict[str, Any] | None = None
        if eff_gpus > 0 and not eff_blind:
            if self.engine.gpu_allocator is None:
                raise ResourceDenied("gx_delegate(gpus>0) requires a configured GpuAllocator", details={"rule": "gpu_allocator_missing"})
            from ..capabilities import procs as _gx_procs
            seat_lease_id = f"seat:{child_id}:{uuid.uuid4().hex[:8]}"
            acq = self.engine.gpu_allocator.acquire(seat_lease_id, 8192, count=eff_gpus, owner_meta={"run_id": self.run_id, "seat_id": child_id, "kind": "seat_lease", "creator_pid": os.getpid(), "creator_started": _gx_procs.process_start_ticks(os.getpid(), raise_unreadable=False)})
            seat_gpu_lease = {"db_path": str(self.engine.gpu_allocator.path), "job_id": seat_lease_id, "uuids": list(acq.get("uuids") or (acq["uuid"],)), "slots": [{"uuid": s["uuid"], "slot": s["slot"], "token": s["token"]} for s in (acq.get("slots") or (acq,))]}

        def _release_seat_gpu_lease(*, never_started: bool = False) -> None:
            if seat_gpu_lease and self.engine.gpu_allocator is not None:
                try:
                    self.engine.gpu_allocator.release_job_slots(str(seat_gpu_lease["job_id"]), list(seat_gpu_lease["slots"]), never_started=never_started)
                except Exception:
                    pass

        is_det_bg = bool(background and self._child_runner is not None and getattr(self._child_runner, "_supports_detached_bg", False))
        payload = {
            "issue": issue, "seat_id": child_id, "module_id": module_id or (child_id if kind == "module" else None),
            "parent": seat_id, "question": question, "refs": ref_list, "blind": eff_blind,
            **({"background": True, "bg_mode": ("detached" if is_det_bg else "thread"), **({} if is_det_bg else {"owner_pid": os.getpid()})} if (background and self._child_runner is not None) else {}),
            "bundle_dir": sandbox_info["bundle_dir"] if sandbox_info else None,
            **({"work_dir": str(branch_work_dir)} if branch_work_dir is not None else {}),
            **({"base_checkpoint": base_cp_id} if base_cp_id else {}),
            **({"session_mode": session_mode, "target_seat_id": target_seat_id} if session_mode else {}),
            **({"model": eff_model} if eff_model else {}),
            **({"effort": eff_effort} if eff_effort else {}),
            **({"gpus": eff_gpus} if eff_gpus else {}),
        }
        try:
            with self.store.tx():
                eid = self.store.append(self.run_id, ev_kind, seat_id, payload, subject_id=child_id)
                self.store.enqueue_outbox(f"wakeup:{self.run_id}:{child_id}:{eid}", eid)
            self._sync_seats()
        except Exception:
            _release_seat_gpu_lease(never_started=True)
            raise

        def _capture_exit_cp() -> tuple[str | None, str | None, list[str], str | None]:
            if eff_blind or branch_work_dir is None or base_cp_path is None or not branch_work_dir.is_dir():
                return None, None, [], None
            try:
                from .workspaces import diff_workspace_files, snapshot_workspace
                if not (ch := diff_workspace_files(base_cp_path, branch_work_dir)):
                    return None, None, [], None
                esnap = snapshot_workspace(branch_work_dir, ws_root / "workspaces")
                return str(esnap["checkpoint_id"]), str(esnap["path"]), ch, None
            except Exception as exc:
                return None, None, [], f"{type(exc).__name__}: {exc}"

        def _subagent_done_args(cres: Any = None, err: Exception | None = None) -> dict[str, Any]:
            is_m = isinstance(cres, Mapping)
            rc, st_raw = (cres.get("returncode") if is_m else None), (str(cres.get("status") or "").lower() if is_m else "")
            ok = (err is None) and (rc is None or rc == 0) and st_raw not in ("codex_unavailable", "error", "failed")
            toks_raw = cres.get("tokens_used") if is_m else None
            toks = int(toks_raw) if isinstance(toks_raw, int) and not isinstance(toks_raw, bool) else None
            tid = str(cres.get("codex_thread_id") or "").strip() or None if is_m else None
            ecp_id, ecp_path, ch_files, cp_err = _capture_exit_cp()
            err_tail = ((str(cres.get("stderr_tail") or "")[-1000:] if is_m else "") + (f"\ncheckpoint_error: {cp_err}" if cp_err else "")).strip()[-1000:]
            return {"rc": rc, "ok": ok, "out_tail": str(cres.get("output_tail") or cres.get("final_message") or "")[-2000:] if is_m else "", "err_tail": err_tail, "err_msg": f"{type(err).__name__}: {err}" if err is not None else (None if ok else (st_raw or "failed")), "tokens_used": toks, "codex_thread_id": tid, "exit_checkpoint": ecp_id, "exit_checkpoint_path": ecp_path, "changed_files": ch_files}

        res: dict[str, Any] = {
            "seat_id": child_id, "kind": kind, "blind": eff_blind, "event_id": eid, "refs": ref_list, "sandbox": sandbox_info,
            **({"work_dir": str(branch_work_dir), "base_checkpoint": base_cp_id, "base_checkpoint_path": str(base_cp_path) if base_cp_path else None} if branch_work_dir is not None else {}),
            **({"session_mode": session_mode, "target_thread_id": target_thread_id, "target_seat_id": target_seat_id, **({"session_fallback": "local_or_cold"} if not target_thread_id else {})} if session_mode else {}),
            **({"model": eff_model} if eff_model else {}), **({"effort": eff_effort} if eff_effort else {}),
            **({"gpus": eff_gpus, "gpu_uuids": ",".join(seat_gpu_lease["uuids"]), "gpu_lease": seat_gpu_lease} if seat_gpu_lease else ({"gpus": eff_gpus} if eff_gpus else {})),
        }
        if self._child_runner is not None:
            if background:
                db_path, run_id_local = self.store.path, self.run_id
                res.update({"background": True, "parent": seat_id, "issue": issue})
                def _persist_bg(cres: Any = None, err: Exception | None = None, *, never_started: bool = False) -> None:
                    try:
                        persist_subagent_completion(db_path, run_id_local, seat_id=child_id, parent=seat_id, issue=issue, blind=eff_blind, opened_event_id=eid, **_subagent_done_args(cres, err))
                    finally:
                        _release_seat_gpu_lease(never_started=never_started)
                if getattr(self._child_runner, "_supports_detached_bg", False):
                    try:
                        det = self._child_runner(child_id, question, res)
                    except Exception as exc:
                        _persist_bg(err=exc, never_started=True)
                        raise
                    if isinstance(det, Mapping) and det.get("detached"):
                        if eff_blind:
                            self._has_detached_blind = True
                        res.update({"status": "RUNNING", "detached_pid": det.get("pid")})
                        return res
                    _persist_bg(cres=det)
                    res["status"] = "COMPLETED"
                    return res
                def _run_bg() -> None:
                    try:
                        _persist_bg(cres=self._child_runner(child_id, question, res))
                    except Exception as exc:
                        _persist_bg(err=exc)
                t = threading.Thread(target=_run_bg, name=f"gx-child-{child_id}-e{eid}", daemon=True)
                self._bg_threads[f"{child_id}:{eid}"] = t
                t.start()
                res["status"] = "RUNNING"
            else:
                def _append_child_done(cres: Any = None, err: Exception | None = None) -> None:
                    info_d = _subagent_done_args(cres=cres, err=err)
                    persist_subagent_completion(self.store.path, self.run_id, seat_id=child_id, parent=seat_id, issue=issue, blind=eff_blind, opened_event_id=eid, enqueue_outbox=False, **info_d)
                    if info_d.get("exit_checkpoint"):
                        res["exit_checkpoint"], res["changed_files"] = info_d["exit_checkpoint"], info_d["changed_files"]
                    if info_d.get("codex_thread_id"):
                        res["codex_thread_id"] = info_d["codex_thread_id"]
                child_ran = False
                try:
                    cres = self._child_runner(child_id, question, res)
                    child_ran = True
                except Exception as exc:
                    _append_child_done(err=exc)
                    raise
                finally:
                    _release_seat_gpu_lease(never_started=not child_ran or not getattr(self._child_runner, "_binds_gpu_lease", False))
                res["child_result"] = cres
                _append_child_done(cres=cres)
        else:
            _release_seat_gpu_lease(never_started=True)
        return res

    def active_background_children(self) -> list[str]:
        alive = [k for k, t in list(self._bg_threads.items()) if t.is_alive()]
        for k in list(self._bg_threads):
            if k not in alive:
                self._bg_threads.pop(k, None)
        self._sync_seats()
        det = [
            sid for sid, inf in self._seats.items()
            if inf.get("background") and inf.get("completed_event_id") is None and inf.get("bg_mode") == "detached"
        ]
        return list(dict.fromkeys([*(k.rsplit(":", 1)[0] for k in alive), *det]))

    def _resolve_or_seal_ref(self, item: str, *, seat_id: str) -> str:
        s = str(item or "").strip()
        if not s:
            return s
        if (arun := self._find_artifact_run(s)) is not None:
            return self._link_ancestor_artifact(arun, s) if arun != self.run_id else s
        self._reconcile_and_pump()
        cand = Path(s) if Path(s).is_absolute() else (self.work_dir / s)
        try:
            cand_res = cand.resolve()
        except Exception:
            return s
        if cand_res.is_file() and not cand.is_symlink() and cand_res.is_relative_to(self.work_dir) and not cand_res.is_relative_to(self.artifacts.blobs_dir.resolve()):
            ed, _ = self._resolve_exec_input_edge(str(cand_res), base_dir=self.work_dir, auto_seal_local=False, seat_id=seat_id)
            if ed is not None and ed.get("ref"):
                return self._link_if_ancestor(str(ed["ref"]))
            if cand_res.is_relative_to((self.work_dir / "out").resolve()):
                if cand_res.stat().st_size > EXEC_AUTO_SEAL_MAX_BYTES:
                    return s
                rel_o = cand_res.relative_to(self.work_dir).as_posix()
                from .catalog import _seal_or_reuse_internal
                if self._has_active_shell_exec():
                    art_act = _seal_or_reuse_internal(
                        self.store, self.artifacts, self.run_id, cand_res.read_bytes(),
                        media_type=_guess_media_type(cand_res), object_type="gx.work_output/1",
                        origin_ref=f"active_exec_unfinalized:{seat_id}:{rel_o}",
                    )
                    if not self.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='source.derived' AND subject_id=? LIMIT 1", (self.run_id, art_act.ref)).fetchone():
                        with self.store.tx():
                            self.store.append(
                                self.run_id, "source.derived", "engine",
                                {"origin_run": self.run_id, "ref": art_act.ref, "parent_edges": [{"corrupt": True, "ref": f"active_exec_unfinalized:{rel_o}"}]},
                                subject_id=art_act.ref,
                            )
                    return art_act.ref
                return _seal_or_reuse_internal(self.store, self.artifacts, self.run_id, cand_res.read_bytes(), media_type=_guess_media_type(cand_res), object_type="gx.work_output/1", origin_ref=f"native_out:{seat_id}:{rel_o}").ref
            ed, _ = self._resolve_exec_input_edge(str(cand_res), base_dir=self.work_dir, auto_seal_local=True, seat_id=seat_id)
            if ed is not None and ed.get("ref"):
                return self._link_if_ancestor(str(ed["ref"]))
        return s

    def _resolve_retraction_targets(self, raw_target: str) -> list[tuple[str, str, str]]:
        t = str(raw_target or "").strip()
        if not t:
            return []
        allowed_runs = [self.run_id, *self._ancestor_run_ids()]
        if (arun := self._find_artifact_run(t)) is not None:
            sid = next((str(ev["payload"].get("source_id") or f"ref:{t}") for ev in reversed(scan_all_events(self.store, arun)) if ev["kind"] in ("source.acquired", "source.materialized") and str((ev.get("payload") or {}).get("ref") or "") == t), f"ref:{t}")
            return [(arun, sid, t)]
        t_norm = t.replace("\\", "/")
        while t_norm.startswith("./"):
            t_norm = t_norm[2:]
        sid_m, path_m, base_m = {}, {}, {}
        for rid in allowed_runs:
            cur_sid, cur_path = {}, {}
            for ev in scan_all_events(self.store, rid):
                if ev["kind"] not in ("source.acquired", "source.materialized"):
                    continue
                p = ev.get("payload") or {}
                if not (eref := str(p.get("ref") or "")):
                    continue
                esid, epath, orun = str(p.get("source_id") or f"ref:{eref}"), str(p.get("path") or ""), str(p.get("origin_run") or rid)
                erel = str(p.get("rel_path") or "").replace("\\", "/")
                while erel.startswith("./"):
                    erel = erel[2:]
                key, tup = (orun, eref), (orun, esid, eref)
                if esid == t:
                    cur_sid.setdefault(key, tup)
                elif (erel and erel == t_norm) or (epath and epath == t):
                    cur_path.setdefault(key, tup)
                elif "/" not in t_norm and ((erel and Path(erel).name == t_norm) or (epath and Path(epath).name == t_norm)):
                    base_m.setdefault(key, tup)
            if cur_sid:
                sid_m.update(cur_sid)
                break
            if cur_path and not path_m:
                path_m.update(cur_path)
        if sid_m:
            return list(sid_m.values())
        if path_m:
            return list(path_m.values())
        if len(base_m) == 1:
            return list(base_m.values())
        if len(base_m) > 1:
            raise SchemaInvalid(f"ambiguous retract_ref {t!r} matches {len(base_m)} distinct sources; pass explicit artifact ref or relative path")
        ed, _ = self._resolve_exec_input_edge(t, base_dir=self.work_dir, auto_seal_local=False)
        if ed is not None and ed.get("ref"):
            return [(str(ed.get("origin_run") or self.run_id), str(ed.get("source_id") or f"path:{t_norm}"), str(ed["ref"]))]
        orig_m = {}
        for rid in allowed_runs:
            for r in self.store.conn.execute("SELECT ref, origin_ref FROM artifacts WHERE run_id=? AND origin_ref IS NOT NULL", (rid,)).fetchall():
                oref = str(r["origin_ref"] or "")
                if oref.endswith(f":{t_norm}") or ("/" not in t_norm and oref.endswith(f"/{t_norm}")):
                    orig_m.setdefault((rid, str(r["ref"])), (rid, oref, str(r["ref"])))
            if orig_m:
                break
        if len(orig_m) > 1:
            raise SchemaInvalid(f"ambiguous retract_ref {t!r} matches {len(orig_m)} artifacts; pass explicit artifact ref or relative path")
        return list(orig_m.values())

    def _collect_retraction_specs(self, raw_items: Any, *, default_reason: str, err_prefix: str) -> list[tuple[str, str, str, str]]:
        if raw_items is None:
            return []
        seq = [raw_items] if isinstance(raw_items, (str, Mapping)) else list(raw_items)
        out, seen = [], set()
        for item in seq:
            raw_t = str((item.get("ref") or item.get("source_id") or item.get("path") or "") if isinstance(item, Mapping) else (item or "")).strip()
            reason_t = str((item.get("reason") if isinstance(item, Mapping) else None) or default_reason).strip() or default_reason
            if not raw_t:
                continue
            if not (resolved := self._resolve_retraction_targets(raw_t)):
                raise SchemaInvalid(f"{err_prefix} not found: {raw_t!r}")
            for tup in resolved:
                if tup not in seen:
                    seen.add(tup)
                    out.append((*tup, reason_t))
        return out

    def _append_retractions_in_tx(self, specs: Sequence[tuple[str, str, str, str]], *, seat_id: str, dedup_existing: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        existing = {(str((ev.get("payload") or {}).get("origin_run") or ""), str((ev.get("payload") or {}).get("source_id") or ""), str((ev.get("payload") or {}).get("ref") or "")) for ev in (scan_all_events(self.store, self.run_id) if dedup_existing else ()) if ev["kind"] == "source.retracted"}
        records, sigs = [], []
        for r_orun, r_sid, r_ref, r_reason in specs:
            sigs.append({"origin_run": r_orun, "source_id": r_sid, "ref": r_ref, "reason": r_reason})
            if dedup_existing and (r_orun, r_sid, r_ref) in existing:
                continue
            reid = self.store.append(self.run_id, "source.retracted", seat_id, {"origin_run": r_orun, "source_id": r_sid, "ref": r_ref, "reason": r_reason}, subject_id=r_ref or r_sid)
            existing.add((r_orun, r_sid, r_ref))
            records.append({"event_id": reid, "origin_run": r_orun, "source_id": r_sid, "ref": r_ref, "reason": r_reason})
        return records, sigs

    # ------------------------------------------------------------ 6. gx_send
    def gx_send(
        self, to: str, text: str, *, refs: Sequence[str] | None = None, relation: str | None = None,
        hypothesis_id: str | None = None, prediction: Mapping[str, Any] | None = None,
        observation: Mapping[str, Any] | None = None, retract_ref: str | Sequence[str] | None = None,
        retract_reason: str | None = None, seat_id: str = "lead", issue: str = "default",
        opened_event_id: int | None = None,
    ) -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"] and retract_ref is not None:
            raise ScopeDenied("blind=True seat cannot retract project sources")
        ref_list = list(refs or ()) if seat["blind"] else [self._resolve_or_seal_ref(str(r), seat_id=seat_id) for r in (refs or ())]
        submissions: list[dict[str, Any]] = []
        if seat["blind"]:
            self._ensure_blind_seat(seat)
            prior_subs = [sub for ev in scan_all_events(self.store, self.run_id) if ev["kind"] == "message.sent" and ev.get("actor") == seat_id for sub in (ev.get("payload") or {}).get("submissions") or () if isinstance(sub, Mapping)]
            submissions = self._get_blind_sandbox().collect_submissions(seat_id, artifacts=self.artifacts, run_id=self.run_id, prior_submissions=prior_subs)
            ref_list.extend(s["ref"] for s in submissions)
        retract_specs = self._collect_retraction_specs(retract_ref, default_reason=str(retract_reason or text or "retracted").strip() or "retracted", err_prefix="retract_ref")
        linked_obs_output_ref = self._resolve_or_seal_ref(str(observation["output_ref"]), seat_id=seat_id) if (isinstance(observation, Mapping) and observation.get("output_ref") and not seat["blind"]) else (self._link_if_ancestor(str(observation["output_ref"])) if (isinstance(observation, Mapping) and observation.get("output_ref")) else None)
        recorded_obs_id, eff_oeid = None, (opened_event_id if opened_event_id is not None else seat.get("opened_event_id"))
        with self.store.tx():
            eid = self.store.append(self.run_id, "message.sent", seat_id, {"issue": issue, "from": seat_id, "to": to, "text": text, "refs": ref_list, "submissions": submissions, **({"opened_event_id": int(eff_oeid)} if seat_id != "lead" and eff_oeid else {})})
            retracted_records, _ = self._append_retractions_in_tx(retract_specs, seat_id=seat_id, dedup_existing=False)
            if seat["blind"] and submissions:
                b_parents = [{"origin_run": self.run_id, "role": "blind_bundle", "ref": str(r)} for r in (seat.get("allowed_refs") or ()) if r]
                for sub in (submissions if b_parents else ()):
                    if sub.get("ref"):
                        self.store.append(self.run_id, "source.derived", seat_id, {"origin_run": self.run_id, "ref": str(sub["ref"]), "parent_edges": b_parents}, subject_id=str(sub["ref"]))
            rel_low, obs_map = str(relation or "").strip().lower(), (dict(observation) if isinstance(observation, Mapping) else {})
            hyp_meta_keys = ("parent", "status", "lesson", "insight", "propagate_to", "checkpoint", "failure_kind")
            hyp_mgmt_rels = ("propose", "predict", "prune", "falsified", "dead_end", "superseded", "insight", "propagate", "leading", "parked")
            if hypothesis_id or rel_low in hyp_mgmt_rels or prediction is not None or any(k in obs_map for k in hyp_meta_keys):
                self.store.append(self.run_id, "hypothesis.noted", seat_id, {"issue": issue, "id": hypothesis_id or f"hyp:{eid}", "relation": relation, "text": text, "refs": ref_list, "prediction": dict(prediction) if prediction else None, **{mk: obs_map[mk] for mk in hyp_meta_keys if obs_map.get(mk) is not None}})
            obs_only_meta = isinstance(observation, Mapping) and bool(obs_map) and rel_low in hyp_mgmt_rels and set(obs_map.keys()).issubset(set(hyp_meta_keys))
            if isinstance(observation, Mapping) and not obs_only_meta:
                obs_payload = {**dict(observation), "issue": issue, **({"output_ref": linked_obs_output_ref} if linked_obs_output_ref is not None else {})}
                norm_top_rel = normalize_relation(relation)
                if norm_top_rel and "relation" not in obs_payload:
                    obs_payload["relation"] = norm_top_rel
                if hypothesis_id:
                    obs_payload["hypothesis_ids"] = list(dict.fromkeys([*(str(x) for x in (obs_payload.get("hypothesis_ids") or ())), hypothesis_id]))
                    eff_rel = normalize_relation(obs_payload.get("relation")) or norm_top_rel
                    sup_l, ref_l = [str(x) for x in (obs_payload.get("supports") or ())], [str(x) for x in (obs_payload.get("refutes") or ())]
                    if eff_rel == "supports" and hypothesis_id not in sup_l and hypothesis_id not in ref_l:
                        obs_payload["supports"] = [*sup_l, hypothesis_id]
                    elif eff_rel == "refutes" and hypothesis_id not in ref_l and hypothesis_id not in sup_l:
                        obs_payload["refutes"] = [*ref_l, hypothesis_id]
                edges, seen_r = [], set()
                for e in obs_payload.get("source_edges") or ():
                    if isinstance(e, Mapping):
                        ed = {**dict(e), **({"origin_run": self._find_artifact_run(str(e["ref"])) or self.run_id} if e.get("ref") and not e.get("origin_run") else {})}
                        edges.append(ed)
                        if ed.get("ref"):
                            seen_r.add((str(ed.get("origin_run") or ""), str(ed["ref"])))
                for r in ref_list:
                    if r and (k_r := (self._find_artifact_run(str(r)) or self.run_id, str(r))) not in seen_r:
                        edges.append({"origin_run": k_r[0], "ref": k_r[1]})
                        seen_r.add(k_r)
                if edges:
                    obs_payload["source_edges"] = edges
                obs_eid = self.store.append(self.run_id, "observation.recorded", seat_id, obs_payload)
                recorded_obs_id = str(obs_payload.get("observation_id") or f"obs:{self.run_id}:{obs_eid}")
            if to not in ("board", seat_id):
                self.store.enqueue_outbox(f"msg:{self.run_id}:{to}:{eid}", eid)
        return {"event_id": eid, "to": to, "refs": ref_list, "submissions": submissions, **({"observation_id": recorded_obs_id} if recorded_obs_id is not None else {}), **({"retracted": retracted_records} if retracted_records else {})}

    # --------------------------------------------------------- 7. gx_publish
    def gx_publish(
        self, report: str, *, refs: Sequence[str] | None = None, final: bool = False, verdict: str | None = None,
        claims: Sequence[str | Mapping[str, Any]] | None = None, retractions: Sequence[str | Mapping[str, Any]] | None = None,
        require_verified: bool = False, seat_id: str = "lead", issue: str = "default",
        op_id: str | None = None, related_stores: Sequence[tuple[Store, str]] = (),
        related_artifacts: Mapping[str, ArtifactStore] | None = None,
    ) -> dict[str, Any]:
        if self._seat(seat_id)["blind"]:
            raise ScopeDenied("blind=True seat cannot call gx_publish; send findings to lead via gx_send")
        if not report or not str(report).strip():
            raise SchemaInvalid("publish requires non-empty report")
        from .evidence import VALID_VERDICTS
        if verdict is not None and verdict not in VALID_VERDICTS:
            raise SchemaInvalid(f"invalid claim_verdict: {verdict!r}")
        pending_retract = self._collect_retraction_specs(retractions, default_reason="retracted_on_publish", err_prefix="retraction target") if retractions else []
        global_refs = [self._resolve_or_seal_ref(str(r), seat_id=seat_id) for r in (refs or ())]
        claim_ids, claim_refs_map = [], {}
        for c in claims or ():
            if not (hid := str((c.get("hypothesis_id") or c.get("id") or "") if isinstance(c, Mapping) else (c or "")).strip()):
                continue
            claim_ids.append(hid)
            if isinstance(c, Mapping) and "refs" in c:
                claim_refs_map[hid] = [self._resolve_or_seal_ref(str(cr), seat_id=seat_id) for cr in (c.get("refs") or ()) if str(cr).strip()]
        retracted_records, retractions_sig = [], []
        if pending_retract:
            with self.store.tx():
                retracted_records, retractions_sig = self._append_retractions_in_tx(pending_retract, seat_id=seat_id, dedup_existing=True)
        res_pub = publish_milestone(
            self.store, self.artifacts, self.run_id, issue=issue, report=report, refs=global_refs, actor=seat_id, final=final,
            claim_verdict=verdict, claimed_hypothesis_ids=claim_ids, claimed_hypothesis_refs=claim_refs_map or None,
            retractions_applied=retracted_records or None, retractions_sig=retractions_sig or None, require_verified=require_verified,
            op_id=op_id, related_stores=related_stores, related_artifacts=related_artifacts,
        )
        if res_pub.get("sealed"):
            from gx_libs.services.study_memory import safe_write_study_card
            safe_write_study_card(self.store, self.artifacts, self.run_id, work_dir=self.work_dir, milestone_report=report)
        return res_pub

    # Convenience provenance helpers (thin wrappers over store events)
    def record_source(self, source_id: str, ref: str, *, origin_run: str | None = None, actor: str = "lead") -> int:
        art = self.artifacts.verify(ref, run_id=origin_run or self.run_id)
        with self.store.tx():
            return self.store.append(self.run_id, "source.acquired", actor, {"origin_run": origin_run or self.run_id, "source_id": source_id, "ref": ref, "sha256": art.sha256}, subject_id=ref)

    def retract_source(self, source_id: str, *, ref: str | None = None, origin_run: str | None = None, reason: str = "retracted", actor: str = "lead") -> int:
        with self.store.tx():
            return self.store.append(self.run_id, "source.retracted", actor, {"origin_run": origin_run or self.run_id, "source_id": source_id, "ref": ref, "reason": reason}, subject_id=ref or source_id)

    def record_observation(self, payload: Mapping[str, Any], *, actor: str = "lead") -> int:
        with self.store.tx():
            return self.store.append(self.run_id, "observation.recorded", actor, dict(payload))
