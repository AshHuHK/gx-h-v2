"""Flexible, Codex-Native Autonomous Research Session for GX v3 (zero p0, zero bio imports).

Key upgrades over v2:
  - Lazy BlindSandbox: ONLY initialized when `blind=True` is actually called (works in any 0700 dir!).
  - Single unified path (`gx_find` <-> `gx_run`): runs ANY `.py` script in `work/`, ANY Python tool/MCP,
    AND ALL 224 installed GX capabilities with 0 leftover placeholders!
  - `gx_exec` auto-seals files written to `work/out/` so brain scripts produce reusable refs in 1 step!
  - `gx_find` auto-reconciles active jobs (`engine.reconcile()`) and previews artifact contents directly!
  - Zero hidden parameters & zero prose regexes: structured fields are cleanly optional on the 7 tools!
"""
from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request
import uuid

from ..errors import IdempotencyConflict, ResourceDenied, SchemaInvalid, ScopeDenied
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.store import Store, canonical_sha256, open_store, strict_json_dumps, strict_json_loads
from .blind import BlindSandbox, _ensure_py_shim_dir
from .catalog import MethodSpec, UnifiedCatalog, bio_library_paths, discover_optional_skills, domain_media_types, domain_uri_shorthands, parse_seeds, read_optional_skill, resolve_default_science_python, validate_or_infer_upstream_output_name
from .evidence import (
    build_run_provenance,
    collect_provenance_graph,
    decode_retraction_graph,
    fold,
    fold_board_delta,
    fold_with_provenance,
    has_concurrent_retraction,
    normalize_relation,
    publish_milestone,
    resolve_retraction,
    run_post_filter,
    scan_all_events,
    summarize_board,
    validate_post_refold_seeds,
)
from .materials import load_rows_from_material, preview_material

CLASH_HTTP_PROXY = "http://127.0.0.1:7890"
CLASH_SOCKS_PROXY = "socks5h://127.0.0.1:7891"
MAX_TOOL_SCHEMA_BYTES = 6144
MCP_SAFE_WAIT_SLICE_SECONDS = 150.0
_CPU_LAUNCH_LOCK = threading.Lock()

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
        "type": "function", "name": "gx_exec",
        "description": "Shell/Python（out/ 自动封存；inputs 按产物声明如 {\"a.csv\":[\"ref\"]}）",
        "inputSchema": _obj({"command": {"type": "string"}, "cwd": {"type": "string"}, "timeout_seconds": {"type": "number"}, "inputs": {"type": "object"}}, ["command"]),
    },
    {
        "type": "function", "name": "gx_fetch",
        "description": "经 Clash 代理抓取网络/文献/数据原件并封存返回 ref",
        "inputSchema": _obj({"url": {"type": "string"}, "output": {"type": "string"}}, ["url"]),
    },
    {
        "type": "function", "name": "gx_find",
        "description": "检索方法/脚本/历史；直接看本地图/PDF页(render=page:N)/表/看板",
        "inputSchema": _obj({"query": {"type": "string"}, "kind": {"type": "string"}, "ref": {"type": "string"}}),
    },
    {
        "type": "function", "name": "gx_run",
        "description": "统一运行脚本/工具/科学方法（wait/cancel 等待或取消）",
        "inputSchema": _obj({
            "method": {"type": "string"},
            "inputs": {"type": "array", "items": _EDGE_SCHEMA},
            "params": {"type": "object"},
            "ops": {"type": "object"},
            "op_id": {"type": "string"},
            "wait": {"type": "boolean", "default": True},
        }, ["method"]),
    },
    {
        "type": "function", "name": "gx_delegate",
        "description": "委派子代理或模块（blind=true 物理盲审；background=true 后台并行）",
        "inputSchema": _obj({
            "question": {"type": "string"},
            "kind": {"type": "string", "enum": ["module", "subagent"], "default": "subagent"},
            "module_id": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "blind": {"type": "boolean", "default": False},
            "background": {"type": "boolean", "default": False},
        }, ["question"]),
    },
    {
        "type": "function", "name": "gx_send",
        "description": "向席位/PI/看板发消息、记录竞争假设或登记结构化观测",
        "inputSchema": _obj({
            "to": {"type": "string"},
            "text": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "relation": {"type": "string"},
            "hypothesis_id": {"type": "string"},
            "prediction": {"type": "object"},
            "observation": {"type": "object"},
        }, ["to", "text"]),
    },
    {
        "type": "function", "name": "gx_publish",
        "description": "发布里程碑或终稿（自动附证据/反证/撤回摘要，不拦截探索分析）",
        "inputSchema": _obj({
            "report": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "final": {"type": "boolean", "default": False},
            "verdict": {"type": "string", "enum": ["SUPPORTED", "REFUTED", "INCONCLUSIVE", "NEGATIVE", "EXPLORATORY"]},
            "claims": {"type": "array", "items": {"type": "string"}},
            "require_verified": {"type": "boolean", "default": False},
        }, ["report"]),
    },
)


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
    db_path: Path | str,
    run_id: str,
    *,
    seat_id: str,
    parent: str,
    issue: str,
    blind: bool,
    rc: int | None = None,
    out_tail: str = "",
    err_tail: str = "",
    err_msg: str | None = None,
    ok: bool | None = None,
    opened_event_id: int | None = None,
) -> int:
    """Shared durable subagent.completed + outbox writer used by thread & detached MCP child reapers."""
    eff_ok = ((err_msg is None) and (rc is None or rc == 0)) if ok is None else bool(ok)
    payload_c: dict[str, Any] = {
        "issue": str(issue or "default"),
        "seat_id": str(seat_id),
        "parent": str(parent or "lead"),
        "blind": bool(blind),
        "status": "OK" if eff_ok else "FAILED",
        "returncode": rc,
        "output_tail": str(out_tail or "")[-2000:],
        "stderr_tail": str(err_tail or "")[-1000:],
        "error": err_msg,
    }
    if opened_event_id is not None:
        payload_c["opened_event_id"] = int(opened_event_id)
    with open_store(Path(db_path)) as bg_store:
        with bg_store.tx():
            ceid = bg_store.append(str(run_id), "subagent.completed", str(seat_id), payload_c, subject_id=str(seat_id))
            bg_store.enqueue_outbox(f"subagent.completed:{run_id}:{seat_id}:{ceid}", ceid)
            return ceid


class ResearchSession:
    """Codex-native flexible autonomous research runtime built cleanly on sealed Stage 0."""

    def __init__(
        self,
        store: Store,
        artifacts: ArtifactStore,
        budgets: BudgetLedger,
        engine: ComputeEngine,
        *,
        run_id: str,
        work_dir: Path,
        budget_ref: str,
        catalog: UnifiedCatalog | None = None,
        load_installed_catalog: bool = True,
        blind_root: Path | None = None,
        fetch_transport: Callable[[str], tuple[bytes, str]] | None = None,
        unshare_bin: str | None = None,
        child_runner: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self.artifacts = artifacts
        self.budgets = budgets
        self.engine = engine
        self.run_id = run_id
        self.budget_ref = budget_ref
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        (self.work_dir / "out").mkdir(exist_ok=True)
        self.catalog = catalog or UnifiedCatalog(load_installed=load_installed_catalog, work_dir=self.work_dir)
        self._fetch_transport = fetch_transport or _default_proxy_fetch
        self._blind_root = blind_root
        self._unshare_bin = unshare_bin
        self._blind: BlindSandbox | None = None  # LAZY: initialized ONLY when blind=True is requested!
        self._has_detached_blind: bool = False
        self._child_runner = child_runner
        self._bg_threads: dict[str, threading.Thread] = {}
        self._seats: dict[str, dict[str, Any]] = {
            "lead": {"seat_id": "lead", "kind": "root", "module_id": None, "blind": False, "parent": None}
        }
        self._modules: dict[str, dict[str, Any]] = {}
        self._published_cache_jobs: set[str] = set()
        self._reusable_job_ids: set[str] = set()
        self._hydrated_event_id = 0
        self._sync_seats()

    def _get_blind_sandbox(self) -> BlindSandbox:
        if self._blind is None:
            self._blind = BlindSandbox(
                protected_paths=[self.work_dir, self.artifacts.root, self.store.path, self.engine.jobs_root],
                blind_root=self._blind_root,
                unshare_bin=self._unshare_bin,
            )
        return self._blind

    def _sync_seats(self) -> None:
        for ev in scan_all_events(self.store, self.run_id, after_event_id=self._hydrated_event_id):
            eid = int(ev["event_id"])
            if eid > self._hydrated_event_id:
                self._hydrated_event_id = eid
            k, p = ev["kind"], ev["payload"]
            if k == "module.opened":
                mid = str(p.get("module_id") or "")
                if mid:
                    eff_blind = bool(self._modules.get(mid, {}).get("blind") or p.get("blind"))
                    self._modules[mid] = {"module_id": mid, "blind": eff_blind, "refs": list(p.get("refs") or ())}
                    self._seats[mid] = {
                        "seat_id": mid, "kind": "module", "module_id": mid, "blind": eff_blind,
                        "parent": ev.get("actor"), "allowed_refs": list(p.get("refs") or ()),
                        "bundle_dir": p.get("bundle_dir"), "question": str(p.get("question") or ""),
                        "opened_event_id": eid,
                    }
            elif k == "subagent.spawned":
                sid = str(p.get("seat_id") or "")
                if sid:
                    pmod = p.get("module_id")
                    eff_blind = bool(p.get("blind") or (pmod and self._modules.get(str(pmod), {}).get("blind")))
                    self._seats[sid] = {
                        "seat_id": sid, "kind": "subagent", "module_id": pmod, "blind": eff_blind,
                        "parent": p.get("parent"), "allowed_refs": list(p.get("refs") or ()),
                        "bundle_dir": p.get("bundle_dir"), "question": str(p.get("question") or ""),
                        "opened_event_id": eid,
                    }

    def _ensure_blind_seat(self, seat: Mapping[str, Any]) -> dict[str, Any]:
        return self._get_blind_sandbox().ensure_provisioned(
            seat_id=str(seat["seat_id"]),
            run_id=self.run_id,
            artifacts=self.artifacts,
            refs=list(seat.get("allowed_refs") or ()),
            question=str(seat.get("question") or ""),
            bundle_dir=seat.get("bundle_dir"),
        )

    def _seat(self, seat_id: str) -> dict[str, Any]:
        self._sync_seats()
        seat = self._seats.get(seat_id)
        if seat is None:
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

    def dispatch(self, tool_name: str, args: Mapping[str, Any], *, seat_id: str = "lead", issue: str = "default") -> dict[str, Any]:
        a = dict(args or {})
        if tool_name == "gx_exec":
            return self.gx_exec(
                str(a["command"]), cwd=a.get("cwd"),
                timeout_seconds=float(a.get("timeout_seconds") or 120.0),
                inputs=a.get("inputs"), seat_id=seat_id,
            )
        if tool_name == "gx_fetch":
            return self.gx_fetch(str(a["url"]), output=a.get("output"), seat_id=seat_id)
        if tool_name == "gx_find":
            return self.gx_find(query=a.get("query"), kind=a.get("kind"), ref=a.get("ref"), seat_id=seat_id)
        if tool_name == "gx_run":
            return self.gx_run(
                str(a["method"]), inputs=a.get("inputs"), params=a.get("params"),
                ops=a.get("ops"), op_id=a.get("op_id"), wait=bool(a.get("wait", True)),
                seat_id=seat_id, issue=issue,
            )
        if tool_name == "gx_delegate":
            return self.gx_delegate(
                str(a["question"]), kind=str(a.get("kind") or "subagent"),
                module_id=a.get("module_id"), refs=a.get("refs"), blind=bool(a.get("blind", False)),
                background=bool(a.get("background", False)),
                seat_id=seat_id, issue=issue,
            )
        if tool_name == "gx_send":
            return self.gx_send(
                str(a["to"]), str(a["text"]), refs=a.get("refs"),
                relation=a.get("relation"), hypothesis_id=a.get("hypothesis_id"),
                prediction=a.get("prediction"), observation=a.get("observation"),
                seat_id=seat_id, issue=issue,
            )
        if tool_name == "gx_publish":
            return self.gx_publish(
                str(a["report"]), refs=a.get("refs"), final=bool(a.get("final", False)),
                verdict=a.get("verdict"), claims=a.get("claims"),
                require_verified=bool(a.get("require_verified", False)),
                seat_id=seat_id, issue=issue,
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
            existing2 = self.store.conn.execute(
                "SELECT ref FROM artifacts WHERE run_id=? AND origin_ref=? LIMIT 1",
                (self.run_id, origin_tag),
            ).fetchone()
            if existing2 is not None:
                return str(existing2["ref"])
            new_art = self.artifacts.register_prepared(
                self.run_id, prep, media_type=orig_art.media_type,
                object_type=orig_art.object_type, origin_ref=origin_tag,
            )
            self.store.append(
                self.run_id, "source.derived", "engine",
                {"origin_run": self.run_id, "ref": new_art.ref, "parent_edges": [{"origin_run": orig_run, "role": "continued_from", "ref": orig_ref}]},
                subject_id=new_art.ref,
            )
            return new_art.ref

    def list_runs(self) -> list[dict[str, Any]]:
        ancestors = set(self._ancestor_run_ids())
        rows = self.store.conn.execute("SELECT run_id, project_ref, status, pins_json FROM runs ORDER BY rowid DESC LIMIT 50").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            rid = str(r["run_id"])
            pins = strict_json_loads(r["pins_json"], require_object=True) if r["pins_json"] else {}
            m_row = self.store.conn.execute(
                "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id DESC LIMIT 1",
                (rid,),
            ).fetchone()
            latest_ms: dict[str, Any] | None = None
            if m_row is not None:
                mp = strict_json_loads(m_row["payload_json"], require_object=True)
                latest_ms = {
                    "event_id": int(m_row["event_id"]),
                    "final": bool(mp.get("final")),
                    "claim_verdict": mp.get("claim_verdict"),
                    "verification_tier": mp.get("verification_tier"),
                    "report_ref": mp.get("report_ref"),
                    "evidence_table_ref": mp.get("evidence_table_ref"),
                    "provenance_ref": mp.get("provenance_ref"),
                }
            out.append({
                "run_id": rid,
                "project_ref": str(r["project_ref"]),
                "status": str(r["status"]),
                "continued_from": pins.get("continued_from"),
                "work_subdir": pins.get("work_subdir"),
                "is_current": rid == self.run_id,
                "is_ancestor": rid in ancestors,
                "latest_milestone": latest_ms,
            })
        return out

    def _run_work_dir(self, run_id: str) -> Path:
        if run_id == self.run_id:
            return self.work_dir
        root = self.store.path.parent.resolve()
        try:
            r = self.store.get_run(run_id)
            wsub = (r.get("pins") or {}).get("work_subdir")
            if wsub:
                return (root / str(wsub)).resolve()
        except Exception:
            pass
        return (root / "work").resolve()

    def _materialize_job_outputs(
        self,
        job_id: str,
        outputs_map: Mapping[str, Any],
        *,
        run_id: str | None = None,
        max_bytes: int = 32 * 1024 * 1024,
    ) -> dict[str, str]:
        """Materialize safe workspace copies under work/results/<job_id>/<rel> with SHA-256 verification & atomic replace."""
        target_run = run_id or self.run_id
        res_dir = (self.work_dir / "results" / job_id).resolve()
        paths: dict[str, str] = {}
        for oname, ent in outputs_map.items():
            oref = ent.get("artifact_ref") if isinstance(ent, Mapping) else (str(ent) if isinstance(ent, str) else None)
            if not oref:
                continue
            try:
                art = self.artifacts.describe(str(oref), run_id=target_run)
                bpath = self.artifacts.blob_path(str(oref), run_id=target_run)
            except Exception:
                continue
            raw_rel = str(oname).replace("\\", "/").lstrip("/")
            rel_parts = [p for p in PurePosixPath(raw_rel).parts if p not in ("", ".", "..", "/")]
            if not rel_parts or "\x00" in raw_rel:
                continue
            dest = (res_dir.joinpath(*rel_parts)).resolve()
            if not dest.is_relative_to(res_dir):
                continue
            if art.bytes <= max_bytes and bpath.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                need_copy = True
                if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == art.bytes:
                    if hashlib.sha256(dest.read_bytes()).hexdigest() == art.sha256:
                        need_copy = False
                if need_copy:
                    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp"
                    shutil.copyfile(bpath, tmp)
                    os.replace(tmp, dest)
                paths[str(oname)] = str(dest)
            else:
                paths[str(oname)] = str(bpath)
        return paths

    def format_job_summary(self, job_id: str, *, run_id: str | None = None, materialize: bool = True) -> dict[str, Any]:
        target_run = run_id or self.run_id
        row = self.store.conn.execute(
            "SELECT job_id, run_id, op_id, status, science_key, exec_json, admission_ref, completion_ref FROM jobs WHERE job_id=? AND run_id=?",
            (job_id, target_run),
        ).fetchone()
        if row is None:
            raise SchemaInvalid(f"unknown job_id {job_id!r} in run {target_run!r}")
        out: dict[str, Any] = {"job_id": str(row["job_id"]), "run_id": target_run, "status": str(row["status"]), "science_key": row["science_key"]}
        try:
            adm = self.artifacts.read_json(str(row["admission_ref"]), run_id=target_run)
            out["method"] = adm.get("capability_version")
        except Exception:
            pass
        ex = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
        if ex.get("cpu_cores"):
            out["cpu_cores"] = ex["cpu_cores"]
        if ex.get("unknown_reason"):
            out["unknown_reason"] = ex["unknown_reason"]
        if row["completion_ref"]:
            out["completion_ref"] = str(row["completion_ref"])
            try:
                comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=target_run)
                out["scientific_verdict"] = comp.get("scientific_verdict")
                if "exit_code" in comp:
                    out["exit_code"] = comp.get("exit_code")
                for dk in ("timed_out", "cancelled", "guard_abort", "integrity_error", "reason", "cleanup_failed_at_exit", "had_rogue_descendants"):
                    if comp.get(dk):
                        out[dk] = comp.get(dk)
                if comp.get("actual_usage") is not None:
                    out["actual_usage"] = comp.get("actual_usage")
                omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
                out["outputs"] = {k: v.get("artifact_ref") for k, v in omap.items() if isinstance(v, Mapping)}
                if materialize and omap and target_run == self.run_id:
                    out["output_paths"] = self._materialize_job_outputs(job_id, omap, run_id=target_run)
                # T3-2: Early diagnostic scalar metrics preview from small summary/report JSON (zero gates!)
                if out["status"] == "SUCCEEDED" and omap:
                    m_prev = self._extract_job_metrics_preview(omap, run_id=target_run)
                    if m_prev:
                        out["metrics_preview"] = m_prev
            except Exception:
                out["completion_corrupt"] = True
        if out["status"] in ("FAILED", "CANCELLED", "OUTCOME_UNKNOWN") and ex.get("job_dir"):
            jdir = Path(str(ex["job_dir"]))
            for lf, key in (("stderr.log", "stderr_tail"), ("stdout.log", "stdout_tail")):
                lp = jdir / lf
                if lp.is_file():
                    txt = lp.read_text(encoding="utf-8", errors="replace")[-1200:].strip()
                    if txt:
                        out[key] = txt
        return out

    def format_job_notification(self, payload: Mapping[str, Any]) -> str:
        jid = str(payload.get("job_id") or "")
        st = str(payload.get("status") or "")
        verdict = payload.get("scientific_verdict")
        try:
            s = self.format_job_summary(jid, materialize=True)
            parts = [f"job_id={jid}", f"method={s.get('method')}", f"status={s['status']}", f"verdict={s.get('scientific_verdict')}"]
            if s.get("timed_out"):
                parts.append("timed_out=True")
            if s.get("reason"):
                parts.append(f"reason={s['reason']}")
            if s.get("outputs"):
                parts.append(f"outputs={s['outputs']}")
            if s.get("output_paths"):
                parts.append(f"paths={s['output_paths']}")
            if s.get("metrics_preview"):
                parts.append(f"metrics={s['metrics_preview']}")
            return "[Job finished]: " + " ".join(parts)
        except Exception:
            return f"[Job finished]: job_id={jid} status={st} verdict={verdict}"

    def _extract_job_metrics_preview(self, outputs_map: Mapping[str, Any], *, run_id: str) -> dict[str, Any]:
        """Extract up to 8 compact diagnostic scalars (prioritizing gx_metrics & nested summaries; preserves 0/False)."""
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
        skip = {"schema", "version", "seed", "batch_size", "folds"}
        out: dict[str, Any] = {}

        def _collect(m: Mapping[str, Any], prefix: str = "") -> None:
            for k, v in m.items():
                if len(out) >= 8:
                    return
                sk = str(k)
                lk = sk.lower()
                if lk in skip or lk.endswith(("_sha256", "_id", "_ref")):
                    continue
                if isinstance(v, (int, float, bool)):
                    out[f"{prefix}{sk}"] = round(v, 4) if (isinstance(v, float) and not isinstance(v, bool)) else v

        for pri_k in ("gx_metrics", "summary", "metrics", "counts", "stats"):
            sub = doc.get(pri_k)
            if isinstance(sub, Mapping):
                _collect(sub, "" if pri_k == "gx_metrics" else f"{pri_k}.")
        _collect(doc)
        return out

    def _resolve_exec_input_edge(
        self,
        spec_item: str,
        *,
        base_dir: Path | None = None,
        auto_seal_local: bool = False,
        seat_id: str = "lead",
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve an artifact ref, materialized job output, or recorded file path into a verified provenance edge (never bare SHA!)."""
        s = str(spec_item or "").strip()
        if not s:
            return None, "empty input reference"
        art_run = self._find_artifact_run(s)
        if art_run is not None:
            return {"origin_run": art_run, "ref": s}, None
        p_raw = Path(s)
        if p_raw.is_absolute():
            cand = p_raw.resolve()
        else:
            bdir = (base_dir or self.work_dir).resolve()
            cand = (bdir / p_raw).resolve()
            if not cand.is_file() and bdir != self.work_dir:
                alt = (self.work_dir / p_raw).resolve()
                if alt.is_file():
                    cand = alt
        if not cand.is_file():
            return None, f"unresolved input {s!r}: file not found"
        raw_bytes = cand.read_bytes()
        cur_sha = hashlib.sha256(raw_bytes).hexdigest()
        cand_str = str(cand)
        allowed_runs = [self.run_id, *self._ancestor_run_ids()]
        path_was_tracked = False

        # 1. Check materialized job outputs under <run_wdir>/results/<job_id>/<rel_output>
        for rid in allowed_runs:
            rdir = (self._run_work_dir(rid) / "results").resolve()
            if cand.is_relative_to(rdir):
                path_was_tracked = True
                rel_res = cand.relative_to(rdir).parts
                if len(rel_res) >= 2:
                    jid = rel_res[0]
                    oname_cand = "/".join(rel_res[1:])
                    jrow = self.store.conn.execute(
                        "SELECT run_id, completion_ref FROM jobs WHERE job_id=? AND run_id=?",
                        (jid, rid),
                    ).fetchone()
                    if jrow and jrow["completion_ref"]:
                        try:
                            comp = self.artifacts.read_json(str(jrow["completion_ref"]), run_id=rid)
                            omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
                            ent = omap.get(oname_cand)
                            if isinstance(ent, Mapping) and ent.get("artifact_ref") and ent.get("sha256") == cur_sha:
                                return {"origin_run": rid, "ref": str(ent["artifact_ref"]), "output_name": oname_cand}, None
                        except Exception:
                            pass

        # 1b. Check GX-issued CAS blob path (<objects>/blobs/<xx>/<sha>) — verify canonical digest binding & uniqueness!
        blobs_root = self.artifacts.blobs_dir.resolve()
        if cand.is_relative_to(blobs_root):
            rel_b = cand.relative_to(blobs_root).parts
            if len(rel_b) != 2 or len(rel_b[1]) != 64 or rel_b[0] != rel_b[1][:2] or not all(c in "0123456789abcdef" for c in rel_b[1].lower()):
                return None, f"invalid CAS blob path {s!r}; pass explicit artifact ref"
            expected_sha = rel_b[1].lower()
            if cur_sha != expected_sha:
                return None, f"corrupted CAS blob {s!r}: expected sha256 {expected_sha}, got {cur_sha}"
            ph_list = ",".join("?" for _ in allowed_runs)
            arows = self.store.conn.execute(
                f"SELECT run_id, ref, origin_ref FROM artifacts WHERE sha256=? AND run_id IN ({ph_list})",
                (expected_sha, *allowed_runs),
            ).fetchall()
            # Collapse continued: aliases pointing to the same root original artifact while keeping distinct sources separate!
            root_groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for ar in arows:
                rr, rf, oref = str(ar["run_id"]), str(ar["ref"]), str(ar["origin_ref"] or "")
                root_k = (rr, rf)
                if oref.startswith("continued:"):
                    parts = oref.split(":", 2)
                    if len(parts) == 3:
                        root_k = (parts[1], parts[2])
                root_groups.setdefault(root_k, []).append((rr, rf))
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

        # 2. Check recorded source.acquired, source.materialized & exec.completed paths resolved against each Run's work_dir!
        # Reject ambiguous historical bindings where multiple distinct acquisitions share BOTH the same path AND same sha256!
        matched_src_owners: dict[tuple[str, str], dict[str, Any]] = {}
        matched_exec_edge: dict[str, Any] | None = None
        for rid in allowed_runs:
            rwdir = self._run_work_dir(rid)
            for ev in reversed(scan_all_events(self.store, rid)):
                k, p = ev["kind"], ev["payload"]
                if k in ("source.acquired", "source.materialized") and p.get("ref"):
                    rec_abs: set[str] = set()
                    if p.get("path"):
                        rec_abs.add(str(Path(str(p["path"])).resolve()))
                    if p.get("rel_path"):
                        rec_abs.add(str((rwdir / str(p["rel_path"])).resolve()))
                    if cand_str in rec_abs:
                        path_was_tracked = True
                        if p.get("sha256") == cur_sha:
                            orun = str(p.get("origin_run") or rid)
                            rf = str(p["ref"])
                            root_k = (orun, rf)
                            try:
                                arow_m = self.store.conn.execute("SELECT origin_ref FROM artifacts WHERE run_id=? AND ref=?", (orun, rf)).fetchone()
                                if arow_m and str(arow_m["origin_ref"] or "").startswith("continued:"):
                                    pts = str(arow_m["origin_ref"]).split(":", 2)
                                    if len(pts) == 3:
                                        root_k = (pts[1], pts[2])
                            except Exception:
                                pass
                            matched_src_owners.setdefault(root_k, {"origin_run": orun, "source_id": p.get("source_id"), "ref": rf})
                elif k == "exec.completed" and matched_exec_edge is None:
                    for so in p.get("sealed_outputs") or ():
                        if isinstance(so, Mapping) and so.get("ref"):
                            spath = str(so.get("path") or "")
                            if spath and str((rwdir / spath).resolve()) == cand_str:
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
        # Unified with gx_run: auto-seal genuinely untracked local workspace files as gx.local_input/1!
        if auto_seal_local:
            origin_tag = f"path:{seat_id}:{cand.name}"
            prev_loc = self.store.conn.execute(
                "SELECT ref FROM artifacts WHERE run_id=? AND object_type='gx.local_input/1' AND origin_ref=? AND sha256=? LIMIT 1",
                (self.run_id, origin_tag, cur_sha),
            ).fetchone()
            if prev_loc is not None:
                return {"origin_run": self.run_id, "ref": str(prev_loc["ref"])}, None
            loc_art = self.artifacts.seal(self.run_id, raw_bytes, media_type=_guess_media_type(cand), object_type="gx.local_input/1", origin_ref=origin_tag)
            return {"origin_run": self.run_id, "ref": loc_art.ref}, None
        return None, f"untracked local path {s!r} (acquire via gx_fetch or pass sealed ref for lineage)"

    # ------------------------------------------------------------ 1. gx_exec
    def gx_exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: float = 120.0,
        inputs: Mapping[str, Any] | Sequence[str] | None = None,
        seat_id: str = "lead",
    ) -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            if inputs:
                raise ScopeDenied("blind=True seat cannot attach project-scoped inputs")
            self._ensure_blind_seat(seat)
            res = self._get_blind_sandbox().exec_command(seat_id, command, timeout_seconds=timeout_seconds)
            with self.store.tx():
                self.store.append(self.run_id, "exec.completed", seat_id, {"blind": True, "returncode": res["returncode"]})
            return res

        run_cwd = (self.work_dir / cwd).resolve() if cwd else self.work_dir
        # Validate optional per-output input lineage mapping upfront; resolve mutable paths INSIDE the execution lock!
        raw_map: dict[str, list[str]] = {}
        if inputs is not None:
            if isinstance(inputs, Mapping):
                for pat, val in inputs.items():
                    vals = [str(val)] if isinstance(val, str) else [str(v) for v in (val or ())]
                    raw_map[str(pat)] = vals
            elif isinstance(inputs, str):
                raw_map["*"] = [inputs]
            elif isinstance(inputs, Sequence):
                raw_map["*"] = [str(v) for v in inputs]
            else:
                raise SchemaInvalid("gx_exec inputs must be a mapping {output_glob: [ref_or_path, ...]} or list")

        out_dir = self.work_dir / "out"
        out_dir.mkdir(exist_ok=True)
        seal_lock_path = self.work_dir / ".gx_out_seal.lock"

        def _snap_out() -> dict[str, tuple[int, int, str]]:
            snap: dict[str, tuple[int, int, str]] = {}
            for p in out_dir.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    st = p.stat()
                    h = hashlib.sha256(p.read_bytes()).hexdigest() if st.st_size <= 8 * 1024 * 1024 else f"sz:{st.st_size}"
                    snap[p.relative_to(out_dir).as_posix()] = (st.st_mtime_ns, st.st_size, h)
            return snap

        # Serialize shared work/out/ input-resolution -> snapshot -> execution -> seal interval!
        input_rules: list[tuple[str, list[dict[str, Any]], list[str]]] = []
        lineage_warnings: list[str] = []
        sealed: list[dict[str, Any]] = []
        derived_to_log: list[tuple[str, list[dict[str, Any]]]] = []
        matched_patterns: set[str] = set()
        timed_out = False
        stdout = ""
        stderr = ""
        rc = 0
        with open(seal_lock_path, "a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                for pat, items in raw_map.items():
                    edges: list[dict[str, Any]] = []
                    unresolved_items: list[str] = []
                    for item in items:
                        ed, warn = self._resolve_exec_input_edge(item, base_dir=run_cwd, auto_seal_local=True, seat_id=seat_id)
                        if ed is not None:
                            edges.append(ed)
                        else:
                            unresolved_items.append(str(item))
                            if warn:
                                lineage_warnings.append(warn)
                    input_rules.append((pat, edges, unresolved_items))
                before = _snap_out()
                py_parts = [str(self.work_dir), *bio_library_paths()]
                if os.environ.get("PYTHONPATH"):
                    py_parts.append(os.environ["PYTHONPATH"])
                sci_py = resolve_default_science_python()
                shim_dir = _ensure_py_shim_dir(self.work_dir, sci_py)
                sci_bins = ([shim_dir] if shim_dir else []) + [str(Path(sci_py).parent)]
                cur_path = os.environ.get("PATH", "")
                eff_path = os.pathsep.join(dict.fromkeys([*sci_bins, *(p for p in cur_path.split(os.pathsep) if p)]))
                env = {
                    **os.environ,
                    "PATH": eff_path,
                    "GX_WORK_DIR": str(self.work_dir),
                    "GX_OUT_DIR": str(out_dir),
                    "PYTHONPATH": os.pathsep.join(dict.fromkeys(py_parts)),
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                env.setdefault("HTTP_PROXY", CLASH_HTTP_PROXY)
                env.setdefault("HTTPS_PROXY", CLASH_HTTP_PROXY)
                env.setdefault("ALL_PROXY", CLASH_SOCKS_PROXY)
                env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")

                # Run in own process group so TimeoutExpired cleanly kills the entire subtree (no stray writes to work/out/!)
                proc = subprocess.Popen(
                    ["/bin/sh", "-c", command],
                    cwd=str(run_cwd), env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                try:
                    stdout, stderr = proc.communicate(timeout=timeout_seconds)
                    rc = int(proc.returncode)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    stdout, stderr = proc.communicate()
                    rc = -9

                if not timed_out:
                    # Index existing sealed out/ files in this run by (rel_path, sha256) so mtime-only rewrites keep their original lineage!
                    prior_out_refs: dict[tuple[str, str], dict[str, Any]] = {}
                    for prev_ev in scan_all_events(self.store, self.run_id):
                        if prev_ev["kind"] == "exec.completed":
                            for so in (prev_ev["payload"].get("sealed_outputs") or ()):
                                if isinstance(so, Mapping) and so.get("path") and so.get("sha256") and so.get("ref"):
                                    prior_out_refs[(str(so["path"]), str(so["sha256"]))] = dict(so)
                    for p in sorted(out_dir.rglob("*")):
                        if not p.is_file() or p.is_symlink():
                            continue
                        st = p.stat()
                        if rc != 0 and st.st_size == 0:
                            continue
                        rel = p.relative_to(out_dir).as_posix()
                        data = p.read_bytes()
                        dsha = hashlib.sha256(data).hexdigest()
                        sig = (st.st_mtime_ns, st.st_size, dsha if st.st_size <= 8 * 1024 * 1024 else f"sz:{st.st_size}")
                        if before.get(rel) != sig:
                            matched_edges: list[dict[str, Any]] = []
                            for pat, edges, unresolved_items in input_rules:
                                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(p.name, pat) or fnmatch.fnmatch(f"out/{rel}", pat):
                                    matched_patterns.add(pat)
                                    for ed in edges:
                                        if ed not in matched_edges:
                                            matched_edges.append(ed)
                                    for uitem in unresolved_items:
                                        ued = {"corrupt": True, "ref": f"unresolved:{uitem}"}
                                        if ued not in matched_edges:
                                            matched_edges.append(ued)
                            # If identical bytes were already sealed at this exact out/ path and no new lineage was attached,
                            # reuse the existing sealed ref instead of creating an orphan zero-parent copy!
                            prev_same = prior_out_refs.get((f"out/{rel}", dsha))
                            if prev_same is not None and not matched_edges:
                                sealed.append({"path": f"out/{rel}", "ref": str(prev_same["ref"]), "sha256": dsha, "bytes": st.st_size, "reused_existing": True})
                                continue
                            art = self.artifacts.seal(self.run_id, data, media_type=_guess_media_type(p), object_type="gx.work_output/1", origin_ref=f"exec:{seat_id}")
                            entry: dict[str, Any] = {"path": f"out/{rel}", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes}
                            if matched_edges:
                                entry["parent_edges"] = matched_edges
                                derived_to_log.append((art.ref, matched_edges))
                            sealed.append(entry)

                for pat, _edges, _unres in input_rules:
                    if pat not in matched_patterns:
                        lineage_warnings.append(f"input lineage pattern {pat!r} matched no newly sealed outputs")

                exec_payload: dict[str, Any] = {
                    "command": command[:500], "cwd": str(run_cwd), "returncode": rc,
                    "timed_out": timed_out, "sealed_outputs": sealed,
                }
                if lineage_warnings:
                    exec_payload["lineage_warnings"] = lineage_warnings
                with self.store.tx():
                    for oref, pedges in derived_to_log:
                        self.store.append(
                            self.run_id, "source.derived", seat_id,
                            {"origin_run": self.run_id, "ref": oref, "parent_edges": pedges},
                            subject_id=oref,
                        )
                    self.store.append(self.run_id, "exec.completed", seat_id, exec_payload)
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

        out_res: dict[str, Any] = {
            "returncode": rc,
            "timed_out": timed_out,
            "stdout": (stdout or "")[-8000:],
            "stderr": (stderr or "")[-4000:],
            "sealed_outputs": sealed,
        }
        if len(stdout or "") > 8000:
            out_res["stdout_truncated"] = True
            out_res["stdout_total_chars"] = len(stdout)
        if len(stderr or "") > 4000:
            out_res["stderr_truncated"] = True
        if lineage_warnings:
            out_res["lineage_warnings"] = lineage_warnings
        return out_res

    # ------------------------------------------------------------ 2. gx_fetch
    def _resolve_fetch_url(self, raw_url: str) -> str:
        s = raw_url.strip()
        low = s.lower()
        if low.startswith("arxiv:"):
            aid = s[6:].strip()
            if aid.lower().endswith(".pdf"):
                aid = aid[:-4]
            return f"https://arxiv.org/pdf/{aid}.pdf"
        if low.startswith("doi:"):
            doi = s[4:].strip()
            if self._fetch_transport is _default_proxy_fetch:
                try:
                    api = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{urllib.parse.quote(doi, safe='/')}?fields=openAccessPdf,url"
                    raw_meta, _ = _default_proxy_fetch(api)
                    meta = json.loads(raw_meta.decode("utf-8"))
                    oa = meta.get("openAccessPdf") if isinstance(meta, Mapping) else None
                    if isinstance(oa, Mapping) and isinstance(oa.get("url"), str) and oa["url"].startswith(("http://", "https://")):
                        return str(oa["url"])
                except Exception:
                    pass
            return f"https://doi.org/{doi}"
        if ":" in s and not low.startswith(("http://", "https://")):
            pref, rest = s.split(":", 1)
            cfg = domain_uri_shorthands().get(pref.strip().lower())
            if cfg:
                rid = rest.strip()
                has_ext = "." in rid and not rid.startswith(".") and not rid.endswith(".")
                stem, ext = rid.rsplit(".", 1) if has_ext else (rid, "")
                tmpl = cfg["with_ext"] if (has_ext and "with_ext" in cfg) else cfg["default"]
                return tmpl.format(
                    id=rid, id_upper=rid.upper(), id_lower=rid.lower(), id_quoted=urllib.parse.quote(rid),
                    stem=stem, stem_upper=stem.upper(), ext=ext, ext_lower=ext.lower(),
                )
        return s

    def gx_fetch(self, url: str, *, output: str | None = None, seat_id: str = "lead") -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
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
            acq_payload: dict[str, Any] = {
                "origin_run": self.run_id, "source_id": src_id, "ref": art.ref,
                "sha256": art.sha256, "url": url, "resolved_url": resolved_url,
            }
            if saved_path:
                acq_payload["path"] = saved_path
                try:
                    acq_payload["rel_path"] = Path(saved_path).relative_to(self.work_dir).as_posix()
                except ValueError:
                    pass
            self.store.append(self.run_id, "source.acquired", seat_id, acq_payload, subject_id=art.ref)
        out_res = {"ref": art.ref, "source_id": src_id, "sha256": art.sha256, "bytes": art.bytes, "media_type": media_type, "path": saved_path}
        if resolved_url != url:
            out_res["resolved_url"] = resolved_url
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
            q_str = (query or "").strip()
            if q_str.lower().startswith("since="):
                since_eid = int(q_str.split("=", 1)[1].strip())
                return {"kind": "board_delta", "run_id": target_run, "delta": fold_board_delta(self.store, self.artifacts, target_run, since_event_id=since_eid)}
            full_board = fold_with_provenance(self.store, self.artifacts, target_run)
            board_view = full_board if q_str.lower() == "full" else summarize_board(full_board)
            return {"kind": "board", "run_id": target_run, "board": board_view}
        if kind_norm == "provenance":
            return {"kind": "provenance", "provenance": build_run_provenance(self.store, self.artifacts, target_run)}
        if kind_norm == "runs":
            return {"kind": "runs", "current_run_id": self.run_id, "runs": self.list_runs()}
        if kind_norm == "jobs":
            lim = 500 if (query or "").strip().lower() == "all" else 100
            rows = self.store.conn.execute("SELECT job_id FROM jobs WHERE run_id=? ORDER BY rowid DESC LIMIT ?", (target_run, lim)).fetchall()
            return {"kind": "jobs", "run_id": target_run, "jobs": [self.format_job_summary(str(r["job_id"]), run_id=target_run, materialize=False) for r in rows]}
        if kind_norm == "inbox":
            msgs = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id)
                if ev["kind"] == "message.sent" and ev["payload"].get("to") in (seat_id, "all")
            ]
            return {"kind": "inbox", "seat_id": seat_id, "messages": msgs[-50:]}
        if kind_norm == "events":
            evs = scan_all_events(self.store, target_run)
            return {"kind": "events", "run_id": target_run, "events": evs[-50:]}

        if ref:
            # 1. Job lookup (current or linked ancestor run)
            jrow = self.store.conn.execute("SELECT job_id, run_id FROM jobs WHERE job_id=?", (ref,)).fetchone()
            if jrow and str(jrow["run_id"]) in allowed_runs:
                jrun = str(jrow["run_id"])
                job = self.engine.get_job(ref)
                summary = self.format_job_summary(ref, run_id=jrun, materialize=(jrun == self.run_id))
                out = {"kind": "job", **job, **summary}
                if job.get("completion_ref"):
                    out["completion"] = self.artifacts.read_json(str(job["completion_ref"]), run_id=jrun)
                return out
            # 1b. Persistent Subagent / Seat lookup (generation-scoped by opened_event_id; blind reviews never vanish after ACK!)
            self._sync_seats()
            if ref in self._seats and ref != "lead":
                sinfo = self._seats[ref]
                min_eid = int(sinfo.get("opened_event_id") or 0)
                evs_s = scan_all_events(self.store, self.run_id, after_event_id=min_eid)
                comp_ev = next((
                    ev["payload"] for ev in reversed(evs_s)
                    if ev["kind"] == "subagent.completed"
                    and str(ev.get("subject_id") or ev["payload"].get("seat_id") or "") == ref
                    and (ev["payload"].get("opened_event_id") is None or int(ev["payload"]["opened_event_id"]) == min_eid)
                ), None)
                msgs_s = [
                    {"event_id": int(ev["event_id"]), **ev["payload"]} for ev in evs_s
                    if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or ev.get("actor") or "") == ref
                ]
                return {
                    "kind": "subagent", "seat_id": ref, "blind": bool(sinfo.get("blind")),
                    "question": sinfo.get("question", ""), "opened_event_id": min_eid,
                    "status": ("COMPLETED" if comp_ev and not comp_ev.get("error") and int(comp_ev.get("returncode") or 0) == 0 else ("FAILED" if comp_ev else "RUNNING")),
                    "completion": comp_ev, "messages": msgs_s,
                }
            # 2. Explicit method card or optional skill lookup
            if kind_norm == "skill":
                sk = read_optional_skill(ref)
                if sk is not None:
                    return sk
                raise SchemaInvalid(f"unknown skill: {ref!r}")
            if kind_norm == "method":
                card = self.catalog.describe_method(ref, work_dir=self.work_dir)
                if card is not None:
                    return {**card, "kind": "method_card"}
            # 3. Artifact lookup (current run OR linked ancestor run!) + multimodal / PDF / XLSX / CSV / JSON preview
            art_run = self._find_artifact_run(ref)
            if art_run is not None:
                art = self.artifacts.describe(ref, run_id=art_run)
                bpath = self.artifacts.blob_path(ref, run_id=art_run)
                pm = preview_material(bpath, media_type=art.media_type, query=query)
                res_art: dict[str, Any] = {
                    "kind": "artifact", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes,
                    "media_type": art.media_type, "object_type": art.object_type,
                    "blob_path": str(bpath),
                    **pm,
                }
                if art_run != self.run_id:
                    res_art["origin_run"] = art_run
                src_j = art.origin_ref if (art.origin_ref and self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, art_run)).fetchone()) else None
                inferred_fn = validate_or_infer_upstream_output_name(self.store, self.artifacts, art_run, art, src_ref=src_j) or art.origin_ref
                j_schema: str | None = None
                if isinstance(pm.get("preview"), Mapping) and isinstance(pm["preview"].get("schema"), str):
                    j_schema = pm["preview"]["schema"]
                elif ("json" in (art.media_type or "").lower() or str(inferred_fn or "").lower().endswith(".json")) and art.bytes <= 2_097_152:
                    try:
                        jdoc = strict_json_loads(bpath.read_bytes())
                        if isinstance(jdoc, Mapping) and isinstance(jdoc.get("schema"), str):
                            j_schema = jdoc["schema"]
                    except Exception:
                        pass
                compat_lim = 30 if (query and "compatible=all" in str(query).lower()) else 8
                compat = self.catalog.compatible_methods_for(
                    object_type=art.object_type, media_type=art.media_type, filename=inferred_fn, json_schema=j_schema, limit=compat_lim,
                )
                if compat:
                    res_art["compatible_methods"] = compat
                return res_art
            # 4. Local workspace file preview (images, PDFs, XLSX, CSV/TSV, text)
            cand = Path(ref) if Path(ref).is_absolute() else (self.work_dir / ref)
            if cand.is_file():
                pm = preview_material(cand, query=query)
                res_f: dict[str, Any] = {"kind": "file", "path": str(cand.resolve()), "bytes": cand.stat().st_size, **pm}
                f_schema = pm["preview"].get("schema") if isinstance(pm.get("preview"), Mapping) and isinstance(pm["preview"].get("schema"), str) else None
                compat_lim = 30 if (query and "compatible=all" in str(query).lower()) else 8
                compat = self.catalog.compatible_methods_for(filename=cand.name, json_schema=f_schema, limit=compat_lim)
                if compat:
                    res_f["compatible_methods"] = compat
                return res_f
            # 5. On-demand Method Card or Optional Skill lookup
            card = self.catalog.describe_method(ref, work_dir=self.work_dir)
            if card is not None:
                return {**card, "kind": "method_card"}
            sk = read_optional_skill(ref)
            if sk is not None:
                return sk
            # Fall through to standard artifact-not-found error
            self.artifacts.describe(ref, run_id=self.run_id)

        anc_dirs = [self._run_work_dir(ar) for ar in self._ancestor_run_ids()]
        cat_res: dict[str, Any] = {"kind": "catalog", "items": self.catalog.search(query=query, kind=kind_norm, extra_work_dirs=anc_dirs)}
        if not query and not kind_norm:
            skills_avail = [s["id"] for s in discover_optional_skills()]
            if skills_avail:
                cat_res["skills_available"] = skills_avail
        return cat_res

    def _resolve_input_edges(
        self,
        inputs: Sequence[Mapping[str, Any]] | None,
        *,
        seat_id: str,
        op_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Accept artifact refs OR local workspace file paths (`path` or file-path `ref`) transparently."""
        prior_by_slot: dict[tuple[str, int], tuple[str | None, str, str]] = {}
        if op_id:
            jrow = self.store.conn.execute(
                "SELECT admission_ref FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1",
                (self.run_id, op_id),
            ).fetchone()
            if jrow is not None and jrow["admission_ref"]:
                try:
                    padm = self.artifacts.read_json(str(jrow["admission_ref"]), run_id=self.run_id)
                    for inp in (padm.get("inputs") or ()) if isinstance(padm, Mapping) else ():
                        if isinstance(inp, Mapping) and inp.get("role") and inp.get("artifact_ref") and inp.get("sha256"):
                            prior_by_slot[(str(inp["role"]), int(inp.get("seq", 0)))] = (
                                inp.get("output"),
                                str(inp["sha256"]),
                                str(inp["artifact_ref"]),
                            )
                except Exception:
                    pass
            # Also recover prior untracked local-input bindings for built-in post_filter / tool op_id replays!
            if not prior_by_slot:
                irow = self.store.conn.execute(
                    "SELECT response_json FROM idempotency WHERE run_id=? AND op_id=?",
                    (self.run_id, op_id),
                ).fetchone()
                if irow is not None and irow["response_json"]:
                    try:
                        iresp = strict_json_loads(irow["response_json"], require_object=True)
                        out_aref = str(iresp.get("artifact_ref") or "")
                        if out_aref:
                            drow = self.store.conn.execute(
                                "SELECT payload_json FROM events WHERE run_id=? AND kind='source.derived' AND subject_id=? ORDER BY event_id ASC LIMIT 1",
                                (self.run_id, out_aref),
                            ).fetchone()
                            if drow is not None and drow["payload_json"]:
                                dpay = strict_json_loads(drow["payload_json"], require_object=True)
                                p_rcounts: dict[str, int] = {}
                                for pe in dpay.get("parent_edges") or ():
                                    if not isinstance(pe, Mapping) or not pe.get("ref"):
                                        continue
                                    prole = str(pe.get("role") or "")
                                    pseq = p_rcounts.get(prole, 0)
                                    p_rcounts[prole] = pseq + 1
                                    try:
                                        part = self.artifacts.describe(str(pe["ref"]), run_id=self.run_id)
                                    except Exception:
                                        continue
                                    if part.object_type == "gx.local_input/1":
                                        pname = pe.get("output")
                                        if not pname and part.origin_ref and part.origin_ref.startswith("path:"):
                                            parts_o = part.origin_ref.split(":", 2)
                                            if len(parts_o) == 3:
                                                pname = parts_o[2]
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
            local_path = e.get("path")
            ref_val = e.get("ref")
            if not local_path and isinstance(ref_val, str):
                # Resolve current-run ref, linked ancestor-run ref (zero-copy CAS link!), or local workspace file seamlessly!
                art_run = self._find_artifact_run(ref_val)
                if art_run is not None and art_run != self.run_id:
                    e["ref"] = self._link_ancestor_artifact(art_run, ref_val)
                elif art_run is None:
                    cand = Path(ref_val) if Path(ref_val).is_absolute() else (self.work_dir / ref_val)
                    if cand.is_file():
                        local_path = str(cand)
            if local_path:
                cand = Path(str(local_path)) if Path(str(local_path)).is_absolute() else (self.work_dir / str(local_path))
                if not cand.is_file():
                    raise SchemaInvalid(f"input file not found: {local_path!r}")
                data = cand.read_bytes()
                sha = hashlib.sha256(data).hexdigest()
                out_name = e.get("output") or cand.name
                # Always resolve tracked acquisitions / exec / job / CAS blob bindings FIRST so distinct equal-byte sources never alias!
                tracked_ed, track_warn = self._resolve_exec_input_edge(str(cand))
                if tracked_ed is not None and tracked_ed.get("ref"):
                    t_run = str(tracked_ed.get("origin_run") or self.run_id)
                    t_ref = str(tracked_ed["ref"])
                    e["ref"] = self._link_ancestor_artifact(t_run, t_ref) if t_run != self.run_id else t_ref
                    if tracked_ed.get("output_name"):
                        e.setdefault("output", str(tracked_ed["output_name"]))
                    elif not cand.resolve().is_relative_to(self.artifacts.blobs_dir.resolve()):
                        # Only default filename for non-producer local files; producer outputs infer exact upstream name in catalog.py!
                        t_art = self.artifacts.describe(e["ref"], run_id=self.run_id)
                        has_prod = bool(
                            t_art.origin_ref
                            and (
                                t_art.origin_ref.startswith(("reused:", "continued:"))
                                or self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (t_art.origin_ref,)).fetchone()
                            )
                        )
                        if not has_prod:
                            e.setdefault("output", cand.name)
                elif cand.resolve().is_relative_to(self.artifacts.blobs_dir.resolve()) or (track_warn and track_warn.startswith(("ambiguous ", "tampered "))):
                    raise SchemaInvalid(track_warn or f"invalid or ambiguous input path {local_path!r}; pass explicit artifact ref")
                else:
                    reused_prior_ref: str | None = None
                    prior = prior_by_slot.get((role, seq))
                    if prior is not None and prior[0] == out_name and prior[1] == sha:
                        try:
                            p_art = self.artifacts.verify(prior[2], run_id=self.run_id)
                            if p_art.sha256 == sha:
                                reused_prior_ref = p_art.ref
                        except Exception:
                            reused_prior_ref = None
                    if reused_prior_ref is not None:
                        e["ref"] = reused_prior_ref
                        e.setdefault("output", cand.name)
                    else:
                        art = self.artifacts.seal(self.run_id, data, media_type=_guess_media_type(cand), object_type="gx.local_input/1", origin_ref=f"path:{seat_id}:{cand.name}")
                        e["ref"] = art.ref
                        e.setdefault("output", cand.name)
                e.pop("path", None)
            out.append(e)
        return out

    def _launch_with_cpu_spread(self, job_id: str, cpu_threads: int) -> dict[str, Any]:
        """Spread concurrent jobs across least-loaded CPU cores at launch boundary (multi-process safe, STAGE0_DIFF=0)."""
        cur_job = self.engine.get_job(job_id)
        if cur_job["status"] != "CREATED":
            return self.engine.launch(job_id, owner="host")
        if not (hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity")):
            return self.engine.launch(job_id, owner="host")
        with _CPU_LAUNCH_LOCK:
            try:
                orig_aff = set(os.sched_getaffinity(0))
            except OSError:
                return self.engine.launch(job_id, owner="host")
            avail = sorted(orig_aff)
            needed = max(1, int(cpu_threads))
            if len(avail) < needed:
                return self.engine.launch(job_id, owner="host")
            now_s = time.time()
            # Serialize core reservation across BOTH threads AND separate OS processes via SQLite BEGIN IMMEDIATE!
            with self.store.tx():
                cur_row = self.store.conn.execute("SELECT status, exec_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if cur_row is None or cur_row["status"] != "CREATED":
                    return self.engine.launch(job_id, owner="host")
                loads = {c: 0 for c in avail}
                rows = self.store.conn.execute(
                    "SELECT job_id, status, exec_json FROM jobs WHERE status IN ('CREATED', 'SUBMITTING', 'RUNNING') AND job_id != ?",
                    (job_id,),
                ).fetchall()
                for r in rows:
                    try:
                        ex = strict_json_loads(r["exec_json"], require_object=True)
                    except Exception:
                        continue
                    cores = ex.get("cpu_cores")
                    if not cores:
                        continue
                    if r["status"] == "CREATED":
                        ts = ex.get("cpu_cores_ts")
                        if not isinstance(ts, (int, float)) or (now_s - float(ts)) > 60.0:
                            continue
                    jdir_s = ex.get("job_dir")
                    if jdir_s:
                        opath = Path(jdir_s) / "outcome.json"
                        if opath.is_file():
                            try:
                                odoc = strict_json_loads(opath.read_bytes(), require_object=True)
                                if "started" in odoc:
                                    continue
                            except Exception:
                                pass
                    for c in cores:
                        if isinstance(c, int) and c in loads:
                            loads[c] += 1
                chosen = sorted(avail, key=lambda c: (loads[c], c))[:needed]
                cur_ex = strict_json_loads(cur_row["exec_json"], require_object=True)
                cur_ex["cpu_cores"] = chosen
                cur_ex["cpu_cores_ts"] = now_s
                self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(cur_ex), job_id))
            try:
                if len(chosen) < len(avail):
                    os.sched_setaffinity(0, set(chosen))
                return self.engine.launch(job_id, owner="host")
            except BaseException:
                # Release reserved cpu_cores AND cancel unstarted CREATED job so budget reservation is never stranded!
                try:
                    with self.store.tx():
                        r_fail = self.store.conn.execute("SELECT status, exec_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                        if r_fail is not None and r_fail["status"] == "CREATED":
                            ex_f = strict_json_loads(r_fail["exec_json"], require_object=True)
                            ex_f.pop("cpu_cores", None)
                            ex_f.pop("cpu_cores_ts", None)
                            self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(ex_f), job_id))
                    cur_after = self.engine.get_job(job_id)
                    if cur_after["status"] == "CREATED":
                        self.engine.cancel(job_id, owner="host", reason="launch_failed_before_start")
                except Exception:
                    pass
                raise
            finally:
                os.sched_setaffinity(0, orig_aff)

    def _reuse_request_sha(self, call: Any, in_list: Sequence[Mapping[str, Any]]) -> str:
        input_sig = [
            {"role": e.get("role"), "output": e.get("output"), "sha256": self.artifacts.describe(str(e["ref"]), run_id=self.run_id).sha256}
            for e in in_list
        ]
        return canonical_sha256({
            "reuse": True, "capability_version": call.capability_version, "science_key": call.science_key,
            "argv_template": list(call.argv_template), "env_python": call.env_python,
            "launch_env": dict(call.launch_env or {}), "effective_seeds": call.effective_seeds,
            "verifier": call.verifier, "inputs": input_sig,
        })

    def _try_cross_run_reuse(
        self,
        *,
        spec: MethodSpec,
        call: Any,
        in_list: Sequence[Mapping[str, Any]],
        call_op: str,
    ) -> dict[str, Any] | None:
        """Opt-in safe cross-run reuse for deterministic reusable methods (unified provenance, atomic idempotency & eligibility)."""
        # If this op_id already ran as a real job (e.g. retry after a cache miss), let engine.submit() handle idempotency!
        if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call_op)).fetchone() is not None:
            return None
        # Bind request hash by content sha256 (not ephemeral local-input ref) so unchanged local retries stay idempotent!
        req_sha = self._reuse_request_sha(call, in_list)
        row_id = self.store.conn.execute(
            "SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?",
            (self.run_id, call_op),
        ).fetchone()
        if row_id is not None:
            if row_id["request_sha"] != req_sha:
                raise IdempotencyConflict(f"op_id {call_op!r} reused with different payload")
            if row_id["response_json"]:
                return strict_json_loads(row_id["response_json"], require_object=True)

        cands = self.store.conn.execute(
            "SELECT job_id, run_id, admission_ref, completion_ref FROM jobs "
            "WHERE science_key=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL ORDER BY rowid DESC",
            (call.science_key,),
        ).fetchall()
        if not cands:
            return None
        for row in cands:
            cand_job_id, cand_run_id = str(row["job_id"]), str(row["run_id"])
            try:
                cand_adm = self.artifacts.read_json(str(row["admission_ref"]), run_id=cand_run_id)
                cand_comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=cand_run_id)
            except Exception:
                continue
            if cand_comp.get("status") != "SUCCEEDED":
                continue
            if (
                cand_adm.get("capability_version") != call.capability_version
                or cand_adm.get("package_sha") != call.resolved.package_sha
                or cand_adm.get("env_python") != call.env_python
                or (cand_adm.get("launch_env") or {}) != (call.launch_env or {})
                or cand_adm.get("effective_seeds") != call.effective_seeds
                or cand_adm.get("verifier") != call.verifier
                or list(cand_adm.get("argv_template") or ()) != list(call.argv_template)
                or cand_adm.get("cwd") != call.cwd
                or list(cand_adm.get("expected_outputs") or ()) != list(call.expected_outputs)
            ):
                continue
            outputs_map = cand_comp.get("outputs") if isinstance(cand_comp.get("outputs"), Mapping) else {}
            if not outputs_map:
                continue
            if call.verifier:
                if cand_comp.get("scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED"):
                    continue
                rec_ref = cand_comp.get("verification_receipt_ref")
                if not rec_ref:
                    continue
                try:
                    rec_doc = self.artifacts.read_json(str(rec_ref), run_id=cand_run_id)
                except Exception:
                    continue
                if rec_doc.get("overall_scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED"):
                    continue
                # Per-output eligibility check: never reuse a candidate carrying an ineligible/contradicted output!
                elig = rec_doc.get("consumption_eligibility")
                if isinstance(elig, list) and elig:
                    elig_by_name: dict[str, list[str]] = {}
                    for r in elig:
                        if isinstance(r, Mapping) and r.get("output_name"):
                            elig_by_name.setdefault(str(r["output_name"]), []).append(
                                str(r.get("eligibility_status") or r.get("status") or "").upper()
                            )
                    if any(
                        (not elig_by_name.get(str(oname))) or any(st not in ("ELIGIBLE", "PASS") for st in elig_by_name[str(oname)])
                        for oname in outputs_map
                    ):
                        continue
            # 1. Verify every output blob physically exists & passes SHA-256 integrity
            verified_outs: list[tuple[str, Any]] = []
            blobs_ok = True
            for oname, ent in sorted(outputs_map.items()):
                oref = ent.get("artifact_ref") if isinstance(ent, Mapping) else None
                if not oref:
                    blobs_ok = False
                    break
                try:
                    verified_outs.append((str(oname), self.artifacts.verify(str(oref), run_id=cand_run_id)))
                except Exception:
                    blobs_ok = False
                    break
            if not blobs_ok:
                continue
            # 2. Verify R15 non-retraction using the EXACT SAME unified provenance collector as publish_milestone!
            graph = collect_provenance_graph(self.store, self.artifacts, [cand_run_id, self.run_id])
            brd = fold(graph["all_evs"], primary_run_id=cand_run_id)
            r_src, r_ref, d_par, d_row = decode_retraction_graph(brd)
            check_edges = [
                {"origin_run": cand_run_id, "ref": str(inp["artifact_ref"])}
                for inp in (cand_adm.get("inputs") or ()) if isinstance(inp, Mapping) and inp.get("artifact_ref")
            ] + [
                {"origin_run": cand_run_id, "ref": art.ref} for _n, art in verified_outs
            ] + [
                {"origin_run": self.run_id, "ref": str(e["ref"])} for e in in_list if e.get("ref")
            ]
            rstat, _ = resolve_retraction(check_edges, r_src, r_ref, d_par, derived_row_parents=d_row)
            if rstat != "VALID" or not self._verify_external_ancestors_live(graph["all_evs"], check_edges, d_par):
                continue
            # 3. Atomic transaction: serialize idempotency + pre-commit retraction freshness + CAS blob registration!
            items_to_commit = [
                (
                    oname, old_art.media_type, old_art.object_type,
                    f"reused:{cand_run_id}:{cand_job_id}:{old_art.ref}",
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
        self,
        *,
        spec: MethodSpec,
        call: Any,
        in_list: Sequence[Mapping[str, Any]],
        call_op: str,
        req_sha: str,
        items: Sequence[tuple[str, str, str, str, Any, Mapping[str, Any] | None, Mapping[str, Any]]],
        extra_res: Mapping[str, Any],
        run_heads: Mapping[str, int] | None = None,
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
                return existing_res, False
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
                "status": "SUCCEEDED", "reused": True, "science_key": call.science_key,
                "env_python": call.env_python, "outputs": new_outputs, **extra_res,
            }
            self.store.complete_idempotent(self.run_id, call_op, out_res)
            return out_res, False

    def _global_cache_dir(self) -> Path | None:
        raw = os.environ.get("GX_GLOBAL_CACHE")
        if raw:
            return Path(raw).expanduser().resolve()
        return None

    def _requeue_if_unlaunched(self, job_id: str) -> None:
        """Restore retryable CREATED state when Stage 0 moved CREATED->SUBMITTING before transient GPU denial (no PID spawned)."""
        with self.store.tx():
            row = self.store.conn.execute(
                "SELECT status, exec_json FROM jobs WHERE job_id=? AND run_id=?",
                (job_id, self.run_id),
            ).fetchone()
            if not row or str(row["status"]) != "SUBMITTING":
                return
            ex = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
            if not ex.get("pid") and not ex.get("cancel_requested"):
                self.store.conn.execute(
                    "UPDATE jobs SET status='CREATED' WHERE job_id=? AND run_id=? AND status='SUBMITTING'",
                    (job_id, self.run_id),
                )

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
        try:
            adm = self.artifacts.read_json(str(row["admission_ref"]), run_id=self.run_id)
            comp = self.artifacts.read_json(str(row["completion_ref"]), run_id=self.run_id)
            exec_doc = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
        except Exception:
            return
        if not isinstance(adm, Mapping) or not isinstance(comp, Mapping):
            return
        cap = str(adm.get("capability_version") or "")
        params = adm.get("params") if isinstance(adm.get("params"), Mapping) else {}
        if "heldout_seeds" in params or adm.get("verifier"):
            self._published_cache_jobs.add(job_id)
            return
        if job_id not in self._reusable_job_ids and exec_doc.get("reusable") is not True:
            spec = self.catalog.resolve_method(cap, work_dir=self.work_dir)
            if spec is None or not spec.reusable:
                self._published_cache_jobs.add(job_id)
                return
        omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
        if not omap:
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
                    tmp_p = dst_p.with_suffix(f".tmp.{os.getpid()}")
                    shutil.copy2(self.artifacts.blob_path(art.ref, run_id=self.run_id), tmp_p)
                    os.replace(tmp_p, dst_p)
                entries[str(oname)] = {"sha256": art.sha256, "bytes": art.bytes, "media_type": art.media_type, "object_type": art.object_type}
                src_out_refs[str(oname)] = str(oref)
            meta = {
                "schema": "gx.global_cache_entry/1",
                "science_key": str(row["science_key"]),
                "capability_version": cap,
                "package_sha": adm.get("package_sha"),
                "env_python": adm.get("env_python"),
                "argv_template": list(adm.get("argv_template") or ()),
                "effective_seeds": adm.get("effective_seeds"),
                "source_db": str(self.store.path.resolve()),
                "source_run": self.run_id,
                "source_job": job_id,
                "source_output_refs": src_out_refs,
                "outputs": entries,
            }
            idx_p = idx_d / f"{row['science_key']}.json"
            tmp_i = idx_p.with_suffix(f".tmp.{os.getpid()}")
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

    def _reconcile_and_pump(self) -> list[str]:
        """Reconcile finished jobs, write-through global cache for async+sync jobs, and launch queued CREATED jobs."""
        try:
            self.engine.reconcile(run_id=self.run_id)
        except Exception:
            pass
        if self._global_cache_dir() is not None:
            for r in self.store.conn.execute(
                "SELECT job_id FROM jobs WHERE run_id=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL",
                (self.run_id,),
            ).fetchall():
                self._publish_job_cache_from_db(str(r["job_id"]))
        launched: list[str] = []
        for r in self.store.conn.execute(
            "SELECT job_id, resources_json FROM jobs WHERE run_id=? AND status='CREATED' ORDER BY rowid ASC",
            (self.run_id,),
        ).fetchall():
            jid = str(r["job_id"])
            try:
                res = strict_json_loads(r["resources_json"], require_object=True) if r["resources_json"] else {}
                c_thr = int(res.get("cpu_threads") or 1)
                self._launch_with_cpu_spread(jid, c_thr)
                launched.append(jid)
            except ResourceDenied as exc:
                rule = str((exc.details or {}).get("rule") or "")
                if self._is_transient_gpu_denial(rule):
                    self._requeue_if_unlaunched(jid)
                    continue
                self._requeue_if_unlaunched(jid)
                try:
                    self.engine.cancel(jid, reason=f"resource_denied:{rule or 'permanent'}")
                except Exception:
                    pass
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
        self,
        *,
        job_ids: Sequence[str],
        seat_ids: Sequence[str],
        mode: str = "any",
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Zero-token-burn selective barrier with MCP-safe <=150s slicing (never kills or limits background jobs)."""
        slice_cap = self._mcp_wait_slice()
        deadline = time.monotonic() + max(1.0, min(slice_cap, float(timeout_seconds)))
        term_states = {"SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"}
        start_pi_eid = int(
            (self.store.conn.execute("SELECT COALESCE(MAX(event_id), 0) AS mx FROM events WHERE run_id=?", (self.run_id,)).fetchone() or {"mx": 0})["mx"]
        )
        explicit_targets = bool(job_ids or seat_ids)
        jlist = [str(x).strip() for x in job_ids if x is not None and str(x).strip()]
        slist = [str(x).strip() for x in seat_ids if x is not None and str(x).strip()]
        if not explicit_targets:
            jlist = [
                str(r["job_id"]) for r in self.store.conn.execute(
                    "SELECT job_id FROM jobs WHERE run_id=? AND status IN ('CREATED', 'SUBMITTING', 'RUNNING')", (self.run_id,),
                ).fetchall()
            ]
        sleep_s = 0.25
        woke = "still_running"
        while True:
            self._reconcile_and_pump()
            self._sync_seats()
            j_done = {}
            for jid in jlist:
                jr = self.store.conn.execute("SELECT status FROM jobs WHERE job_id=? AND run_id=?", (jid, self.run_id)).fetchone()
                j_done[jid] = str(jr["status"]) if jr else "UNKNOWN"
            s_done = {}
            for sid in slist:
                min_eid = int((self._seats.get(sid) or {}).get("opened_event_id") or 0)
                s_rows = self.store.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id=? AND event_id>? ORDER BY event_id DESC LIMIT 10",
                    (self.run_id, sid, min_eid),
                ).fetchall()
                matched_s = None
                for sr in s_rows:
                    sp = strict_json_loads(sr["payload_json"], require_object=True)
                    if sp.get("opened_event_id") is None or min_eid <= 0 or int(sp["opened_event_id"]) == min_eid:
                        matched_s = sp
                        break
                s_done[sid] = matched_s
            pi_msgs = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id, after_event_id=start_pi_eid)
                if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or "").lower() == "pi"
            ]
            done_flags = [st in term_states for st in j_done.values()] + [val is not None for val in s_done.values()]
            if pi_msgs:
                woke = "pi_steer"
                break
            if not done_flags:
                woke = "nothing_pending"
                break
            if (mode == "all" and all(done_flags)) or (mode != "all" and any(done_flags)):
                woke = "completed"
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(sleep_s, rem))
            sleep_s = min(1.5, sleep_s * 1.4)
        jobs_out = {jid: self.format_job_summary(jid, materialize=True) for jid in jlist if self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (jid, self.run_id)).fetchone()}
        seats_out: dict[str, Any] = {}
        for sid in slist:
            msgs = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id)
                if ev["kind"] == "message.sent" and str(ev["payload"].get("from") or "") == sid
            ]
            seats_out[sid] = {"completed": s_done.get(sid) is not None, "completion": s_done.get(sid), "messages": msgs[-5:]}
        return {"kind": "wait", "mode": mode, "woke_reason": woke, "jobs": jobs_out, "seats": seats_out, "pi_messages": pi_msgs}

    def _verify_external_ancestors_live(
        self,
        all_evs: Sequence[Mapping[str, Any]],
        check_edges: Sequence[Mapping[str, Any]],
        d_par: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
        *,
        _visited: set[tuple[str, str, str]] | None = None,
    ) -> bool:
        """Recursively verify any transitive external global-cache ancestors reachable from check_edges."""
        ext_imports: dict[tuple[str, str], Mapping[str, Any]] = {}
        for ev in all_evs:
            if ev["kind"] == "job.reused" and ev["payload"].get("reused_from_global_cache") and ev["payload"].get("ref"):
                ext_imports[(str(ev["run_id"]), str(ev["payload"]["ref"]))] = ev["payload"]
        if not ext_imports:
            return True
        q_anc = [(str(e["origin_run"]), str(e["ref"])) for e in check_edges if e.get("origin_run") and e.get("ref")]
        vis_anc: set[tuple[str, str]] = set()
        while q_anc:
            cur = q_anc.pop(0)
            if cur in vis_anc:
                continue
            vis_anc.add(cur)
            imp = ext_imports.get(cur)
            if imp is not None:
                anc_meta = imp.get("origin_meta")
                if not isinstance(anc_meta, Mapping) or not self._verify_global_cache_origin_live(anc_meta, _visited=_visited):
                    return False
            for par in d_par.get(cur, ()):
                if par.get("origin_run") and par.get("ref"):
                    q_anc.append((str(par["origin_run"]), str(par["ref"])))
        return True

    def _verify_global_cache_origin_live(self, meta: Mapping[str, Any], *, _visited: set[tuple[str, str, str]] | None = None) -> bool:
        """Fail-closed cross-project R15 retraction check (verifies actual completion outputs, hashes & transitive external ancestry)."""
        src_db_raw, src_run, src_job = meta.get("source_db"), str(meta.get("source_run") or ""), str(meta.get("source_job") or "")
        want_skey = str(meta.get("science_key") or "")
        outs_meta = meta.get("outputs") if isinstance(meta.get("outputs"), Mapping) else None
        if not src_db_raw or not src_run or not src_job or not want_skey or not outs_meta:
            return False
        src_db = Path(str(src_db_raw))
        if not src_db.is_file() or not (src_db.parent / "objects" / "blobs").is_dir():
            return False
        visit_key = (str(src_db.resolve()), src_run, src_job)
        seen = set(_visited or ())
        if visit_key in seen:
            return True
        seen.add(visit_key)
        ro_conn: sqlite3.Connection | None = None
        try:
            ro_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
            ro_conn.row_factory = sqlite3.Row
            src_store = Store(src_db, ro_conn)
            jrow = ro_conn.execute(
                "SELECT status, science_key, admission_ref, completion_ref FROM jobs WHERE run_id=? AND job_id=?",
                (src_run, src_job),
            ).fetchone()
            if not jrow or str(jrow["status"]) != "SUCCEEDED" or str(jrow["science_key"] or "") != want_skey or not jrow["admission_ref"] or not jrow["completion_ref"]:
                return False
            src_arts = ArtifactStore(src_store, src_db.parent / "objects")
            src_adm = src_arts.read_json(str(jrow["admission_ref"]), run_id=src_run)
            src_comp = src_arts.read_json(str(jrow["completion_ref"]), run_id=src_run)
            if not isinstance(src_comp, Mapping) or src_comp.get("status") != "SUCCEEDED":
                return False
            comp_outs = src_comp.get("outputs") if isinstance(src_comp.get("outputs"), Mapping) else {}
            if set(comp_outs.keys()) != set(outs_meta.keys()):
                return False
            actual_out_refs: list[str] = []
            for oname, om in outs_meta.items():
                cent = comp_outs.get(oname)
                if not isinstance(cent, Mapping) or not isinstance(om, Mapping):
                    return False
                oref = str(cent.get("artifact_ref") or "")
                csha = str(cent.get("sha256") or "")
                if not oref or not csha or csha != str(om.get("sha256") or ""):
                    return False
                actual_out_refs.append(oref)
            graph = collect_provenance_graph(src_store, src_arts, [src_run])
            brd = fold(graph["all_evs"], primary_run_id=src_run)
            r_src, r_ref, d_par, d_row = decode_retraction_graph(brd)
            check_edges = [
                {"origin_run": src_run, "ref": str(inp["artifact_ref"])}
                for inp in ((src_adm.get("inputs") or ()) if isinstance(src_adm, Mapping) else ())
                if isinstance(inp, Mapping) and inp.get("artifact_ref")
            ] + [{"origin_run": src_run, "ref": oref} for oref in actual_out_refs]
            rstat, _ = resolve_retraction(check_edges, r_src, r_ref, d_par, derived_row_parents=d_row)
            return rstat == "VALID" and self._verify_external_ancestors_live(graph["all_evs"], check_edges, d_par, _visited=seen)
        except Exception:
            return False
        finally:
            if ro_conn is not None:
                ro_conn.close()

    def _try_global_cache_reuse(
        self,
        *,
        spec: MethodSpec,
        call: Any,
        in_list: Sequence[Mapping[str, Any]],
        call_op: str,
    ) -> dict[str, Any] | None:
        """Read-through station-wide cross-project cache reuse with fail-closed origin R15 retraction verification."""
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
        if (
            meta.get("capability_version") != call.capability_version
            or meta.get("package_sha") != call.resolved.package_sha
            or meta.get("env_python") != call.env_python
            or list(meta.get("argv_template") or ()) != list(call.argv_template)
            or meta.get("effective_seeds") != call.effective_seeds
        ):
            return None
        src_run, src_job = meta.get("source_run"), meta.get("source_job")
        if src_run and src_job and self.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND job_id=? LIMIT 1", (str(src_run), str(src_job))
        ).fetchone() is not None:
            return None
        if not self._verify_global_cache_origin_live(meta):
            return None
        outs_meta = meta.get("outputs")
        if not isinstance(outs_meta, Mapping) or not outs_meta:
            return None
        origin_meta = {
            "source_db": meta.get("source_db"), "source_run": src_run, "source_job": src_job,
            "science_key": meta.get("science_key"), "outputs": dict(outs_meta),
        }
        items_to_commit = []
        for oname, om in sorted(outs_meta.items()):
            if not isinstance(om, Mapping) or not om.get("sha256"):
                return None
            bp = cdir / "blobs" / str(om["sha256"])[:2] / str(om["sha256"])
            if not bp.is_file():
                return None
            raw = bp.read_bytes()
            if hashlib.sha256(raw).hexdigest() != str(om["sha256"]):
                return None
            items_to_commit.append((
                str(oname), str(om.get("media_type") or "application/octet-stream"),
                str(om.get("object_type") or "gx.cached_output/1"),
                f"reused:global_cache:{call.science_key[:16]}:{oname}",
                self.artifacts.prepare_bytes(raw), None,
                {"reused_from_global_cache": True, "source_run": src_run, "origin_meta": origin_meta},
            ))
        cur_parents = [{"origin_run": self.run_id, "role": e.get("role"), "ref": str(e["ref"])} for e in in_list if e.get("ref")]
        local_heads: dict[str, int] | None = None
        if cur_parents:
            graph = collect_provenance_graph(self.store, self.artifacts, [self.run_id])
            local_heads = graph["run_heads"]
            brd = fold(graph["all_evs"], primary_run_id=self.run_id)
            r_src, r_ref, d_par, d_row = decode_retraction_graph(brd)
            rstat, _ = resolve_retraction(cur_parents, r_src, r_ref, d_par, derived_row_parents=d_row)
            if rstat != "VALID":
                return None
        res_g, _ = self._commit_reused_outputs(
            spec=spec, call=call, in_list=in_list, call_op=call_op, req_sha=self._reuse_request_sha(call, in_list),
            items=items_to_commit, extra_res={"reused_from_global_cache": True},
            run_heads=local_heads, pre_commit_check=lambda: self._verify_global_cache_origin_live(meta),
        )
        return res_g

    # ------------------------------------------------------------ 4. gx_run
    def gx_run(
        self,
        method: str,
        *,
        inputs: Sequence[Mapping[str, Any]] | None = None,
        params: Mapping[str, Any] | None = None,
        ops: Mapping[str, Any] | None = None,
        op_id: str | None = None,
        wait: bool = True,
        seat_id: str = "lead",
        issue: str = "default",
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
            )
        if method in ("cancel", "cancel_job"):
            jid = str(p_dict.get("job_id") or ops_dict.get("job_id") or op_id or "").strip()
            if not jid:
                raise SchemaInvalid("cancel requires params.job_id")
            reason = str(p_dict.get("reason") or "cancelled_by_lead")
            done = self.engine.cancel(jid, owner="host", reason=reason)
            if wait and done["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                try:
                    done = self.engine.wait(jid, timeout_seconds=15.0)
                except Exception:
                    done = self.engine.get_job(jid)
            return {
                "kind": "cancel", "job_id": jid, "status": done["status"],
                "completion_ref": done.get("completion_ref"), "reason": reason,
            }

        # 1. Built-in post_filter (deterministic, auto-logged as filter.applied + post_hoc shift check)
        if method in ("post_filter", "post_filter@builtin"):
            if "rows" in p_dict and in_list:
                raise SchemaInvalid("post_filter accepts either params.rows or inputs, not both")
            in_sig = [
                {
                    "role": e.get("role"),
                    "ref": str(e["ref"]),
                    "output": e.get("output"),
                    "sha256": self.artifacts.describe(str(e["ref"]), run_id=self.run_id).sha256,
                }
                for e in in_list if e.get("ref")
            ]
            req_sha = canonical_sha256({"method": "post_filter", "inputs": in_sig, "params": p_dict})
            selected_edge: Mapping[str, Any] | None = None
            if "rows" in p_dict:
                rows = p_dict["rows"]
            elif in_list:
                table_edges = [e for e in in_list if e.get("role") == "table"]
                if len(table_edges) == 1:
                    selected_edge = table_edges[0]
                elif len(in_list) == 1:
                    selected_edge = in_list[0]
                else:
                    raise SchemaInvalid("post_filter requires a single input edge (or exactly one edge with role='table')")
                t_ref = str(selected_edge["ref"])
                t_art = self.artifacts.verify(t_ref, run_id=self.run_id)
                if selected_edge.get("output"):
                    src_j = t_art.origin_ref if (t_art.origin_ref and self.store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (t_art.origin_ref, self.run_id)).fetchone()) else None
                    validate_or_infer_upstream_output_name(
                        self.store, self.artifacts, self.run_id, t_art,
                        out_name=str(selected_edge["output"]), src_ref=src_j, role=str(selected_edge.get("role") or "table"),
                    )
                rows = load_rows_from_material(
                    self.artifacts.blob_path(t_ref, run_id=self.run_id),
                    sheet=p_dict.get("sheet"),
                    media_type=t_art.media_type,
                )
            else:
                raise SchemaInvalid("post_filter requires either params.rows or an input table ref/path")
            cver = str(p_dict.get("criteria_version") or f"v:{p_dict['metric']}_{p_dict.get('direction', 'le')}_{p_dict['threshold']}")
            res = run_post_filter(
                rows,
                criteria_version=cver,
                metric=str(p_dict["metric"]),
                threshold=float(p_dict["threshold"]),
                direction=str(p_dict.get("direction", "le")),
                id_field=str(p_dict.get("id_field", "id")),
                missing_rule=str(p_dict.get("missing_rule", "exclude")),
                post_hoc=bool(p_dict.get("post_hoc", False)),
                prior_criteria_version=p_dict.get("prior_criteria_version"),
            )
            if p_dict.get("sheet") is not None:
                res["sheet"] = str(p_dict["sheet"])
            blob = self.artifacts.prepare_bytes(strict_json_dumps(res).encode("utf-8"))
            parent_edges = (
                [{"origin_run": self.run_id, "role": selected_edge.get("role"), "ref": str(selected_edge["ref"]), **({"output": selected_edge["output"]} if selected_edge.get("output") else {})}]
                if selected_edge and selected_edge.get("ref")
                else []
            )
            with self.store.tx():
                if op_id:
                    is_new, existing_pf = self.store.begin_idempotent(self.run_id, op_id, req_sha)
                    if not is_new and existing_pf is not None:
                        return existing_pf
                art_out = self.artifacts.register_prepared(
                    self.run_id, blob, media_type="application/json",
                    object_type="gx.post_filter_result/1", origin_ref=f"post_filter:{issue}",
                )
                if parent_edges:
                    self.store.append(
                        self.run_id, "source.derived", seat_id,
                        {"origin_run": self.run_id, "ref": art_out.ref, "parent_edges": parent_edges},
                        subject_id=art_out.ref,
                    )
                eid = self.store.append(self.run_id, "filter.applied", seat_id, {"issue": issue, "artifact_ref": art_out.ref, **res})
                out_pf = {"kind": "post_filter", "event_id": eid, "artifact_ref": art_out.ref, "sha256": art_out.sha256, **res}
                if op_id:
                    self.store.complete_idempotent(self.run_id, op_id, out_pf)
            return out_pf

        # 2. Registered Python callable / MCP tool (instant execution, auto-sealed + source.derived!)
        fn = self.catalog.get_callable(method)
        if fn is not None:
            req_sha = canonical_sha256({"method": method, "inputs": in_list, "params": p_dict, "ops": ops_dict})
            if op_id:
                row = self.store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (self.run_id, op_id)).fetchone()
                if row is not None:
                    if row["request_sha"] != req_sha:
                        raise IdempotencyConflict(f"op_id {op_id!r} reused with different payload")
                    if row["response_json"]:
                        return strict_json_loads(row["response_json"], require_object=True)
            parent_edges = []
            for e in in_list:
                art_in = self.artifacts.verify(str(e["ref"]), run_id=self.run_id)
                parent_edges.append({"origin_run": self.run_id, "role": e.get("role"), "ref": art_in.ref, "sha256": art_in.sha256})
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

        # 3. Unified MethodSpec resolution: ANY `.py` script in `work/` OR ANY of the 224 installed GX tools!
        raw_reuse = ops_dict.pop("reuse", False)
        if not isinstance(raw_reuse, bool):
            raise SchemaInvalid(f"ops.reuse must be a boolean, got {raw_reuse!r}")
        want_reuse = raw_reuse is True

        spec = self.catalog.resolve_method(
            method,
            work_dir=self.work_dir,
            input_roles=[str(e["role"]) for e in in_list],
            param_names=list(p_dict.keys()),
        )
        if spec is None:
            raise SchemaInvalid(f"unknown method or script: {method!r} (tip: pass a .py path in work/ or search via gx_find)")

        effective_seeds: list[int] | None = None
        if "heldout_seeds" in p_dict:
            effective_seeds = validate_post_refold_seeds(parse_seeds(p_dict.get("search_seeds")), parse_seeds(p_dict["heldout_seeds"]))
        elif "seeds" in p_dict:
            parsed_s = parse_seeds(p_dict["seeds"])
            effective_seeds = parsed_s or None
        elif "seed" in p_dict and p_dict["seed"] is not None:
            effective_seeds = parse_seeds(p_dict["seed"])

        caller_explicit_wall = "wall_seconds" in ops_dict
        script_implicit_wall_fit: bool | None = None
        script_fitted_wall: int | None = None
        if spec.source_mode == "script" and spec.resources.get("wall_seconds") == 300:
            jprev = self.store.conn.execute("SELECT resources_json, exec_json FROM jobs WHERE run_id=? AND op_id=? ORDER BY attempt_id ASC LIMIT 1", (self.run_id, op_id)).fetchone() if op_id else None
            if jprev is not None:
                prev_exec = strict_json_loads(jprev["exec_json"], require_object=True) if jprev["exec_json"] else {}
                prev_res = strict_json_loads(jprev["resources_json"], require_object=True) if jprev["resources_json"] else {}
                prev_implicit = prev_exec.get("implicit_wall_fit")
                if prev_implicit is True and caller_explicit_wall:
                    raise IdempotencyConflict(f"op_id {op_id!r} originally used implicit wall_seconds, cannot replay with explicit override")
                if prev_implicit is False and not caller_explicit_wall:
                    raise IdempotencyConflict(f"op_id {op_id!r} originally used explicit wall_seconds, cannot replay implicitly")
                if not caller_explicit_wall:
                    if prev_implicit is True and prev_exec.get("implicit_wall_fitted") is not None:
                        ops_dict["wall_seconds"] = int(prev_exec["implicit_wall_fitted"])
                    elif prev_implicit is None and isinstance(prev_res.get("wall_seconds"), (int, float)) and int(prev_res["wall_seconds"]) != 300:
                        ops_dict["wall_seconds"] = int(prev_res["wall_seconds"])
            else:
                script_implicit_wall_fit = not caller_explicit_wall
                if not caller_explicit_wall:
                    try:
                        bst = self.budgets.state(self.budget_ref)
                        lim, sp, resv = bst.get("limits") or {}, bst.get("spent") or {}, bst.get("reserved") or {}
                        cpu_t = max(1, int(ops_dict.get("cpu_threads") or spec.resources.get("cpu_threads") or 1))
                        caps = [300]
                        if "cpu_seconds" in lim:
                            rem = float(lim["cpu_seconds"]) - float(sp.get("cpu_seconds", 0)) - float(resv.get("cpu_seconds", 0))
                            if 1.0 <= rem < 300 * cpu_t:
                                caps.append(max(1, int(rem // cpu_t)))
                        if "wall_seconds" in lim:
                            rem = float(lim["wall_seconds"]) - float(sp.get("wall_seconds", 0)) - float(resv.get("wall_seconds", 0))
                            if 1.0 <= rem < 300:
                                caps.append(max(1, int(rem)))
                        if min(caps) < 300:
                            ops_dict["wall_seconds"] = script_fitted_wall = min(caps)
                    except Exception:
                        pass

        call_op = op_id or f"run:{spec.method_id}:{uuid.uuid4().hex[:12]}"
        call = spec.to_bound_call(
            run_id=self.run_id, op_id=call_op, edges=in_list, params=p_dict, ops=ops_dict or None,
            artifacts=self.artifacts, store=self.store, budget_ref=self.budget_ref,
            effective_seeds=effective_seeds,
        )

        # Opt-in cross-run & cross-project compute reuse for deterministic reusable methods (both installed & gx_libs/methods single-file primitives!)
        if want_reuse and spec.reusable and "heldout_seeds" not in p_dict:
            reused_res = self._try_cross_run_reuse(spec=spec, call=call, in_list=in_list, call_op=call_op)
            if reused_res is None:
                reused_res = self._try_global_cache_reuse(spec=spec, call=call, in_list=in_list, call_op=call_op)
            if reused_res is not None:
                return reused_res

        self._reconcile_and_pump()
        existed_before_submit = self.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1",
            (self.run_id, call_op),
        ).fetchone() is not None
        job = self.engine.submit(call)
        is_reusable_job = bool(spec.reusable and "heldout_seeds" not in p_dict)
        if is_reusable_job:
            self._reusable_job_ids.add(job["job_id"])
        if not existed_before_submit and (script_implicit_wall_fit is not None or is_reusable_job):
            with self.store.tx():
                jex_row = self.store.conn.execute("SELECT exec_json FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()
                if jex_row is not None and jex_row["exec_json"]:
                    cur_ex_w = strict_json_loads(jex_row["exec_json"], require_object=True)
                    changed_ex = False
                    if script_implicit_wall_fit is not None and "implicit_wall_fit" not in cur_ex_w:
                        cur_ex_w["implicit_wall_fit"] = bool(script_implicit_wall_fit)
                        cur_ex_w["implicit_wall_fitted"] = script_fitted_wall
                        changed_ex = True
                    if is_reusable_job and cur_ex_w.get("reusable") is not True:
                        cur_ex_w["reusable"] = True
                        changed_ex = True
                    if changed_ex:
                        self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(cur_ex_w), job["job_id"]))
        queued_rule: str | None = None
        try:
            job = self._launch_with_cpu_spread(job["job_id"], int(call.resolved.cpu_threads))
        except ResourceDenied as exc:
            rule = str((exc.details or {}).get("rule") or "")
            if not wait and self._is_transient_gpu_denial(rule):
                self._requeue_if_unlaunched(job["job_id"])
                queued_rule = rule
            else:
                raise
        if "heldout_seeds" in p_dict:
            with self.store.tx():
                self.store.append(
                    self.run_id, "refold.scheduled", seat_id,
                    {"issue": issue, "job_id": job["job_id"], "search_seeds": parse_seeds(p_dict.get("search_seeds")), "heldout_seeds": effective_seeds},
                    subject_id=job["job_id"],
                )
        out: dict[str, Any] = {
            "kind": "job", "method": spec.method_id, "job_id": job["job_id"], "op_id": call_op,
            "status": "QUEUED" if queued_rule else job["status"],
            "science_key": call.science_key, "env_python": call.env_python or sys.executable,
            **({"queued_reason": queued_rule} if queued_rule else {}),
        }
        if want_reuse:
            out["reused"] = False
        if (job.get("exec") or {}).get("cpu_cores"):
            out["cpu_cores"] = list(job["exec"]["cpu_cores"])
        if wait:
            wait_cap = min(float(call.resolved.wall_seconds or 60) + 15.0, self._mcp_wait_slice())
            done = self.engine.wait(job["job_id"], timeout_seconds=wait_cap)
            self._publish_job_cache_from_db(job["job_id"])
            self._reconcile_and_pump()
            out.update(self.format_job_summary(job["job_id"], materialize=True))
            out["method"] = spec.method_id
            if out["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
                out["still_running"] = True
                out["hint"] = f"Job continues in background (MCP wait slice {int(wait_cap)}s); call gx_run('wait', params={{'job_ids': ['{job['job_id']}']}}) or gx_find(ref='{job['job_id']}')."
                return out
            jdir = Path((done.get("exec") or {}).get("job_dir") or "")
            if jdir.is_dir():
                for lf, key in (("stdout.log", "stdout_tail"), ("stderr.log", "stderr_tail")):
                    lp = jdir / lf
                    if lp.is_file() and key not in out:
                        txt = lp.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
                        if txt:
                            out[key] = txt
            if spec.source_mode == "script" and out["status"] == "SUCCEEDED" and not out.get("outputs"):
                out["hint"] = "Script produced 0 sealed outputs; write files into $GX_OUT_DIR (or --out) to seal and pass them downstream."
        return out

    # -------------------------------------------------------- 5. gx_delegate
    def gx_delegate(
        self,
        question: str,
        *,
        kind: str = "subagent",
        module_id: str | None = None,
        refs: Sequence[str] | None = None,
        blind: bool = False,
        background: bool = False,
        seat_id: str = "lead",
        issue: str = "default",
    ) -> dict[str, Any]:
        parent = self._seat(seat_id)
        eff_blind = bool(blind or parent["blind"])
        ref_list = list(refs or ())
        if parent["blind"]:
            allowed = set(parent.get("allowed_refs") or ())
            if ref_list and not set(ref_list).issubset(allowed):
                raise ScopeDenied("blind seat cannot grant refs outside its own bundle")
            if not ref_list:
                ref_list = list(allowed)
        else:
            # Transparently link authorized ancestor-run refs so blind review bundles can inspect parent artifacts cleanly!
            norm_refs: list[str] = []
            for r in ref_list:
                sr = str(r)
                arun = self._find_artifact_run(sr)
                norm_refs.append(self._link_ancestor_artifact(arun, sr) if (arun and arun != self.run_id) else sr)
            ref_list = norm_refs

        child_id = module_id if (kind == "module" and module_id) else f"{kind}_{uuid.uuid4().hex[:8]}"
        sandbox_info: dict[str, Any] | None = None
        if eff_blind:
            sandbox_info = self._get_blind_sandbox().provision(
                seat_id=child_id, run_id=self.run_id, artifacts=self.artifacts, refs=ref_list, question=question
            )

        ev_kind = "module.opened" if kind == "module" else "subagent.spawned"
        payload = {
            "issue": issue, "seat_id": child_id, "module_id": module_id or (child_id if kind == "module" else None),
            "parent": seat_id, "question": question, "refs": ref_list, "blind": eff_blind,
            "bundle_dir": sandbox_info["bundle_dir"] if sandbox_info else None,
        }
        with self.store.tx():
            eid = self.store.append(self.run_id, ev_kind, seat_id, payload, subject_id=child_id)
            self.store.enqueue_outbox(f"wakeup:{self.run_id}:{child_id}:{eid}", eid)
        self._sync_seats()

        res: dict[str, Any] = {"seat_id": child_id, "kind": kind, "blind": eff_blind, "event_id": eid, "refs": ref_list, "sandbox": sandbox_info}
        # If a live AgentLoop / Codex child runner is attached, run inline OR durably in background!
        if self._child_runner is not None:
            if background:
                db_path = self.store.path
                run_id_local = self.run_id
                res["background"] = True
                res["parent"] = seat_id
                res["issue"] = issue

                def _persist_bg_completion(child_res: Any = None, err: Exception | None = None) -> None:
                    rc = child_res.get("returncode") if isinstance(child_res, Mapping) else None
                    st_raw = str(child_res.get("status") or "").lower() if isinstance(child_res, Mapping) else ""
                    ok = (err is None) and (rc is None or rc == 0) and st_raw not in ("codex_unavailable", "error", "failed")
                    out_tail = str(child_res.get("output_tail") or child_res.get("final_message") or "") if isinstance(child_res, Mapping) else ""
                    err_tail = str(child_res.get("stderr_tail") or "") if isinstance(child_res, Mapping) else ""
                    err_msg = f"{type(err).__name__}: {err}" if err is not None else (st_raw if not ok and st_raw else None)
                    persist_subagent_completion(
                        db_path, run_id_local, seat_id=child_id, parent=seat_id, issue=issue,
                        blind=eff_blind, rc=rc, out_tail=out_tail, err_tail=err_tail, err_msg=err_msg, ok=ok,
                        opened_event_id=eid,
                    )

                # If child runner natively supports detached background subprocesses (survives MCP server exit!), invoke directly!
                if getattr(self._child_runner, "_supports_detached_bg", False):
                    det = self._child_runner(child_id, question, res)
                    if isinstance(det, Mapping) and det.get("detached"):
                        if eff_blind:
                            self._has_detached_blind = True
                        res["status"] = "RUNNING"
                        res["detached_pid"] = det.get("pid")
                        return res
                    _persist_bg_completion(child_res=det)
                    res["status"] = "COMPLETED"
                    return res

                def _run_bg() -> None:
                    try:
                        cres = self._child_runner(child_id, question, res)
                        _persist_bg_completion(child_res=cres)
                    except Exception as exc:
                        _persist_bg_completion(err=exc)

                t = threading.Thread(target=_run_bg, name=f"gx-child-{child_id}-e{eid}", daemon=True)
                self._bg_threads[f"{child_id}:{eid}"] = t
                t.start()
                res["status"] = "RUNNING"
            else:
                try:
                    cres = self._child_runner(child_id, question, res)
                except Exception as exc:
                    with self.store.tx():
                        self.store.append(
                            self.run_id, "subagent.completed", child_id,
                            {"issue": issue, "seat_id": child_id, "parent": seat_id, "blind": eff_blind, "status": "FAILED", "returncode": None, "output_tail": "", "stderr_tail": "", "error": f"{type(exc).__name__}: {exc}", "opened_event_id": eid},
                            subject_id=child_id,
                        )
                    raise
                res["child_result"] = cres
                rc_i = cres.get("returncode") if isinstance(cres, Mapping) else None
                st_i = str(cres.get("status") or "").lower() if isinstance(cres, Mapping) else ""
                ok_i = (rc_i is None or rc_i == 0) and st_i not in ("codex_unavailable", "error", "failed")
                out_i = str(cres.get("output_tail") or cres.get("final_message") or "")[-2000:] if isinstance(cres, Mapping) else ""
                err_i = str(cres.get("stderr_tail") or "")[-1000:] if isinstance(cres, Mapping) else ""
                with self.store.tx():
                    self.store.append(
                        self.run_id, "subagent.completed", child_id,
                        {"issue": issue, "seat_id": child_id, "parent": seat_id, "blind": eff_blind, "status": "OK" if ok_i else "FAILED", "returncode": rc_i, "output_tail": out_i, "stderr_tail": err_i, "error": None if ok_i else (st_i or "failed"), "opened_event_id": eid},
                        subject_id=child_id,
                    )
        return res

    def active_background_children(self) -> list[str]:
        alive_keys = [k for k, t in list(self._bg_threads.items()) if t.is_alive()]
        for k in list(self._bg_threads):
            if k not in alive_keys:
                self._bg_threads.pop(k, None)
        return list(dict.fromkeys(k.rsplit(":", 1)[0] for k in alive_keys))

    # ------------------------------------------------------------ 6. gx_send
    def gx_send(
        self,
        to: str,
        text: str,
        *,
        refs: Sequence[str] | None = None,
        relation: str | None = None,
        hypothesis_id: str | None = None,
        prediction: Mapping[str, Any] | None = None,
        observation: Mapping[str, Any] | None = None,
        seat_id: str = "lead",
        issue: str = "default",
    ) -> dict[str, Any]:
        seat = self._seat(seat_id)
        ref_list = list(refs or ())
        submissions: list[dict[str, Any]] = []
        if seat["blind"]:
            self._ensure_blind_seat(seat)
            prior_subs = [
                sub
                for ev in scan_all_events(self.store, self.run_id)
                if ev["kind"] == "message.sent" and ev.get("actor") == seat_id
                for sub in (ev.get("payload") or {}).get("submissions") or ()
                if isinstance(sub, Mapping)
            ]
            submissions = self._get_blind_sandbox().collect_submissions(
                seat_id, artifacts=self.artifacts, run_id=self.run_id, prior_submissions=prior_subs,
            )
            ref_list.extend(s["ref"] for s in submissions)
        # Pre-link ancestor output_ref outside SQLite write lock so file staging never runs inside store.tx()!
        linked_obs_output_ref: str | None = None
        if isinstance(observation, Mapping) and observation.get("output_ref"):
            oref_raw = str(observation["output_ref"])
            orun_found = self._find_artifact_run(oref_raw)
            if orun_found and orun_found != self.run_id:
                linked_obs_output_ref = self._link_ancestor_artifact(orun_found, oref_raw)
        recorded_obs_id: str | None = None
        with self.store.tx():
            eid = self.store.append(
                self.run_id, "message.sent", seat_id,
                {"issue": issue, "from": seat_id, "to": to, "text": text, "refs": ref_list, "submissions": submissions},
            )
            # Link blind seat submitted artifacts back to its provisioned bundle inputs (closes E149 -> E202 retraction gap!)
            if seat["blind"] and submissions:
                b_parents = [{"origin_run": self.run_id, "role": "blind_bundle", "ref": str(r)} for r in (seat.get("allowed_refs") or ()) if r]
                if b_parents:
                    for sub in submissions:
                        if sub.get("ref"):
                            self.store.append(
                                self.run_id, "source.derived", seat_id,
                                {"origin_run": self.run_id, "ref": str(sub["ref"]), "parent_edges": b_parents},
                                subject_id=str(sub["ref"]),
                            )
            if hypothesis_id or relation in ("propose", "predict") or prediction is not None:
                self.store.append(
                    self.run_id, "hypothesis.noted", seat_id,
                    {"issue": issue, "id": hypothesis_id or f"hyp:{eid}", "relation": relation, "text": text, "refs": ref_list, "prediction": dict(prediction) if prediction else None},
                )
            if isinstance(observation, Mapping):
                # Dispatch issue is authoritative so nested observation.issue never splits hypothesis & observation!
                obs_payload = {**dict(observation), "issue": issue}
                if linked_obs_output_ref is not None:
                    obs_payload["output_ref"] = linked_obs_output_ref
                norm_top_rel = normalize_relation(relation)
                if norm_top_rel and "relation" not in obs_payload:
                    obs_payload["relation"] = norm_top_rel
                if hypothesis_id:
                    hids = [str(x) for x in (obs_payload.get("hypothesis_ids") or ())]
                    if hypothesis_id not in hids:
                        hids.append(hypothesis_id)
                    obs_payload["hypothesis_ids"] = hids
                    eff_rel = normalize_relation(obs_payload.get("relation")) or norm_top_rel
                    sup_list = [str(x) for x in (obs_payload.get("supports") or ())]
                    ref_list_h = [str(x) for x in (obs_payload.get("refutes") or ())]
                    if eff_rel == "supports" and hypothesis_id not in sup_list and hypothesis_id not in ref_list_h:
                        sup_list.append(hypothesis_id)
                        obs_payload["supports"] = sup_list
                    elif eff_rel == "refutes" and hypothesis_id not in ref_list_h and hypothesis_id not in sup_list:
                        ref_list_h.append(hypothesis_id)
                        obs_payload["refutes"] = ref_list_h
                # Normalize origin_run on EVERY existing source_edge BEFORE deduplicating with top-level refs!
                edges: list[dict[str, Any]] = []
                seen_r: set[tuple[str, str]] = set()
                for e in obs_payload.get("source_edges") or ():
                    if not isinstance(e, Mapping):
                        continue
                    ed = dict(e)
                    if ed.get("ref") and not ed.get("origin_run"):
                        ed["origin_run"] = self._find_artifact_run(str(ed["ref"])) or self.run_id
                    k_e = (str(ed.get("origin_run") or ""), str(ed.get("ref") or ""))
                    edges.append(ed)
                    if ed.get("ref"):
                        seen_r.add(k_e)
                for r in ref_list:
                    if not r:
                        continue
                    r_run = self._find_artifact_run(str(r)) or self.run_id
                    if (r_run, str(r)) not in seen_r:
                        edges.append({"origin_run": r_run, "ref": str(r)})
                        seen_r.add((r_run, str(r)))
                if edges:
                    obs_payload["source_edges"] = edges
                obs_eid = self.store.append(self.run_id, "observation.recorded", seat_id, obs_payload)
                recorded_obs_id = str(obs_payload.get("observation_id") or f"obs:{self.run_id}:{obs_eid}")
            if to not in ("board", seat_id):
                self.store.enqueue_outbox(f"msg:{self.run_id}:{to}:{eid}", eid)
        res_send: dict[str, Any] = {"event_id": eid, "to": to, "refs": ref_list, "submissions": submissions}
        if recorded_obs_id is not None:
            res_send["observation_id"] = recorded_obs_id
        return res_send

    # --------------------------------------------------------- 7. gx_publish
    def gx_publish(
        self,
        report: str,
        *,
        refs: Sequence[str] | None = None,
        final: bool = False,
        verdict: str | None = None,
        claims: Sequence[str] | None = None,
        require_verified: bool = False,
        seat_id: str = "lead",
        issue: str = "default",
        op_id: str | None = None,
        related_stores: Sequence[tuple[Store, str]] = (),
        related_artifacts: Mapping[str, ArtifactStore] | None = None,
    ) -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            raise ScopeDenied("blind=True seat cannot call gx_publish; send findings to lead via gx_send")
        resolved_refs: list[str] = []
        for r in refs or ():
            sr = str(r)
            arun = self._find_artifact_run(sr)
            resolved_refs.append(self._link_ancestor_artifact(arun, sr) if (arun and arun != self.run_id) else sr)
        return publish_milestone(
            self.store, self.artifacts, self.run_id,
            issue=issue, report=report, refs=resolved_refs, actor=seat_id, final=final,
            claim_verdict=verdict, claimed_hypothesis_ids=list(claims or ()),
            require_verified=require_verified, op_id=op_id,
            related_stores=related_stores, related_artifacts=related_artifacts,
        )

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
