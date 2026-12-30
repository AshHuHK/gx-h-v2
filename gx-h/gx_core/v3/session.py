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

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request
import uuid

from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.store import Store, canonical_sha256, open_store, strict_json_dumps, strict_json_loads
from .blind import BlindSandbox
from .catalog import MethodSpec, UnifiedCatalog, bio_library_paths, parse_seeds
from .evidence import (
    collect_provenance_graph,
    fold,
    publish_milestone,
    resolve_retraction,
    run_post_filter,
    scan_all_events,
    validate_post_refold_seeds,
)
from .materials import load_rows_from_material, preview_material

CLASH_HTTP_PROXY = "http://127.0.0.1:7890"
CLASH_SOCKS_PROXY = "socks5h://127.0.0.1:7891"
MAX_TOOL_SCHEMA_BYTES = 6144
_CPU_LAUNCH_LOCK = threading.Lock()

_EDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"role": {"type": "string"}, "ref": {"type": "string"}, "path": {"type": "string"}, "output": {"type": "string"}},
    "required": ["role"],
}


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        s["required"] = required
    return s


RESIDENT_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function", "name": "gx_exec",
        "description": "在共享工作区运行任意 Shell/Python 命令（写入 work/out/ 的文件自动封存并返回 ref）",
        "inputSchema": _obj({"command": {"type": "string"}, "cwd": {"type": "string"}, "timeout_seconds": {"type": "number"}}, ["command"]),
    },
    {
        "type": "function", "name": "gx_fetch",
        "description": "经 Clash 代理抓取网络/文献/PDB 原件并封存返回 ref",
        "inputSchema": _obj({"url": {"type": "string"}, "output": {"type": "string"}}, ["url"]),
    },
    {
        "type": "function", "name": "gx_find",
        "description": "检索工具/脚本/方法、预览产物内容、查询作业最新状态或查看假设看板与收件箱",
        "inputSchema": _obj({"query": {"type": "string"}, "kind": {"type": "string"}, "ref": {"type": "string"}}),
    },
    {
        "type": "function", "name": "gx_run",
        "description": "统一运行任意工作区 .py 脚本、Python/MCP 工具或已安装科学方法（自动封存产物与血缘）",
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
        "description": "委派子代理或开设模块（仅显式 blind=true 时启用物理盲审隔离；background=true 可后台并行）",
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
        "description": "发布里程碑或终稿（自动附带证据/反证/撤回摘要，不拦截大脑自写探索分析）",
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
            if k in ("module.opened", "module.recycled"):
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
            return self.gx_exec(str(a["command"]), cwd=a.get("cwd"), timeout_seconds=float(a.get("timeout_seconds") or 120.0), seat_id=seat_id)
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

    # ------------------------------------------------------------ 1. gx_exec
    def gx_exec(self, command: str, *, cwd: str | None = None, timeout_seconds: float = 120.0, seat_id: str = "lead") -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            self._ensure_blind_seat(seat)
            res = self._get_blind_sandbox().exec_command(seat_id, command, timeout_seconds=timeout_seconds)
            with self.store.tx():
                self.store.append(self.run_id, "exec.completed", seat_id, {"blind": True, "returncode": res["returncode"]})
            return res

        run_cwd = (self.work_dir / cwd).resolve() if cwd else self.work_dir
        out_dir = self.work_dir / "out"
        out_dir.mkdir(exist_ok=True)

        def _snap_out() -> dict[str, tuple[int, int, str]]:
            snap: dict[str, tuple[int, int, str]] = {}
            for p in out_dir.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    st = p.stat()
                    h = hashlib.sha256(p.read_bytes()).hexdigest() if st.st_size <= 8 * 1024 * 1024 else f"sz:{st.st_size}"
                    snap[p.relative_to(out_dir).as_posix()] = (st.st_mtime_ns, st.st_size, h)
            return snap

        before = _snap_out()
        py_parts = [str(self.work_dir), *bio_library_paths()]
        if os.environ.get("PYTHONPATH"):
            py_parts.append(os.environ["PYTHONPATH"])
        env = {
            **os.environ,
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
        timed_out = False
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

        # Auto-seal any new or modified files written into work/out/ (skip empty 0-byte leftovers from failed commands!)
        sealed: list[dict[str, Any]] = []
        if not timed_out:
            for p in sorted(out_dir.rglob("*")):
                if not p.is_file() or p.is_symlink():
                    continue
                st = p.stat()
                if rc != 0 and st.st_size == 0:
                    continue
                rel = p.relative_to(out_dir).as_posix()
                data = p.read_bytes()
                sig = (st.st_mtime_ns, st.st_size, hashlib.sha256(data).hexdigest() if st.st_size <= 8 * 1024 * 1024 else f"sz:{st.st_size}")
                if before.get(rel) != sig:
                    mt = "application/json" if p.suffix.lower() == ".json" else ("text/plain" if p.suffix.lower() in (".txt", ".csv", ".tsv", ".md", ".py", ".fasta", ".a3m") else "application/octet-stream")
                    art = self.artifacts.seal(self.run_id, data, media_type=mt, object_type="gx.work_output/1", origin_ref=f"exec:{seat_id}")
                    sealed.append({"path": f"out/{rel}", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes})

        with self.store.tx():
            self.store.append(
                self.run_id, "exec.completed", seat_id,
                {"command": command[:500], "cwd": str(run_cwd), "returncode": rc, "timed_out": timed_out, "sealed_outputs": sealed},
            )
        return {
            "returncode": rc,
            "timed_out": timed_out,
            "stdout": (stdout or "")[-8000:],
            "stderr": (stderr or "")[-4000:],
            "sealed_outputs": sealed,
        }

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
        src_id = f"fetch:{art.sha256[:12]}"
        with self.store.tx():
            self.store.append(
                self.run_id, "source.acquired", seat_id,
                {"origin_run": self.run_id, "source_id": src_id, "ref": art.ref, "sha256": art.sha256, "url": url, "resolved_url": resolved_url},
                subject_id=art.ref,
            )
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

        # Auto-reconcile any finished ComputeEngine jobs so status is ALWAYS fresh!
        try:
            self.engine.reconcile(run_id=self.run_id)
        except Exception:
            pass

        if ref:
            # 1. Job lookup
            jrow = self.store.conn.execute("SELECT job_id FROM jobs WHERE job_id=? AND run_id=?", (ref, self.run_id)).fetchone()
            if jrow:
                job = self.engine.get_job(ref)
                out = {"kind": "job", **job}
                if job.get("completion_ref"):
                    out["completion"] = self.artifacts.read_json(str(job["completion_ref"]), run_id=self.run_id)
                return out
            # 2. Explicit method card lookup when kind=='method'
            if kind == "method":
                card = self.catalog.describe_method(ref, work_dir=self.work_dir)
                if card is not None:
                    return {**card, "kind": "method_card"}
            # 3. Artifact lookup + multimodal / PDF / XLSX / CSV / JSON preview
            arow = self.store.conn.execute("SELECT 1 FROM artifacts WHERE ref=? AND run_id=?", (ref, self.run_id)).fetchone()
            if arow is not None:
                art = self.artifacts.describe(ref, run_id=self.run_id)
                bpath = self.artifacts.blob_path(ref, run_id=self.run_id)
                pm = preview_material(bpath, media_type=art.media_type, query=query)
                return {
                    "kind": "artifact", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes,
                    "media_type": art.media_type, "object_type": art.object_type,
                    "blob_path": str(bpath),
                    **pm,
                }
            # 4. Local workspace file preview (images, PDFs, XLSX, CSV/TSV, text)
            cand = Path(ref) if Path(ref).is_absolute() else (self.work_dir / ref)
            if cand.is_file():
                pm = preview_material(cand, query=query)
                return {"kind": "file", "path": str(cand.resolve()), "bytes": cand.stat().st_size, **pm}
            # 5. On-demand Method Card lookup (e.g. gx_find(ref='deposited-macrocycle-qc@1') or 'post_filter')
            card = self.catalog.describe_method(ref, work_dir=self.work_dir)
            if card is not None:
                return {**card, "kind": "method_card"}
            # Fall through to standard artifact-not-found error
            self.artifacts.describe(ref, run_id=self.run_id)

        if kind in ("hypothesis", "board"):
            return {"kind": "board", "board": fold(scan_all_events(self.store, self.run_id), primary_run_id=self.run_id)}
        if kind == "inbox":
            msgs = [
                ev["payload"] for ev in scan_all_events(self.store, self.run_id)
                if ev["kind"] == "message.sent" and ev["payload"].get("to") in (seat_id, "all")
            ]
            return {"kind": "inbox", "seat_id": seat_id, "messages": msgs[-50:]}
        if kind == "jobs":
            rows = self.store.conn.execute("SELECT job_id, status, science_key FROM jobs WHERE run_id=? ORDER BY rowid DESC LIMIT 30", (self.run_id,)).fetchall()
            return {"kind": "jobs", "jobs": [dict(r) for r in rows]}
        if kind == "events":
            evs = scan_all_events(self.store, self.run_id)
            return {"kind": "events", "events": evs[-50:]}

        return {"kind": "catalog", "items": self.catalog.search(query=query, kind=kind)}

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
                # If ref is not an existing artifact in store but IS an existing local workspace file, seal it seamlessly!
                exists_art = self.store.conn.execute("SELECT 1 FROM artifacts WHERE ref=? AND run_id=?", (ref_val, self.run_id)).fetchone()
                if exists_art is None:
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
                else:
                    sfx = cand.suffix.lower()
                    mt = "application/json" if sfx == ".json" else ("chemical/x-mmcif" if sfx in (".cif", ".mmcif") else ("chemical/x-pdb" if sfx == ".pdb" else "text/plain" if sfx in (".txt", ".csv", ".tsv", ".fasta", ".fa", ".a3m", ".yaml", ".yml") else "application/octet-stream"))
                    art = self.artifacts.seal(self.run_id, data, media_type=mt, object_type="gx.local_input/1", origin_ref=f"path:{seat_id}:{cand.name}")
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

    def _try_cross_run_reuse(
        self,
        *,
        spec: MethodSpec,
        call: Any,
        in_list: Sequence[Mapping[str, Any]],
        seat_id: str,
        call_op: str,
        explicit_op_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Opt-in safe cross-run reuse for deterministic installed methods (unified provenance, atomic idempotency & eligibility)."""
        # If this op_id already ran as a real job (e.g. retry after a cache miss), let engine.submit() handle idempotency!
        if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call_op)).fetchone() is not None:
            return None
        # Bind request hash by content sha256 (not ephemeral local-input ref) so unchanged local retries stay idempotent!
        input_sig = []
        for e in in_list:
            art_i = self.artifacts.describe(str(e["ref"]), run_id=self.run_id)
            input_sig.append({"role": e.get("role"), "output": e.get("output"), "sha256": art_i.sha256})
        req_sha = canonical_sha256({
            "reuse": True, "capability_version": call.capability_version, "science_key": call.science_key,
            "argv_template": list(call.argv_template), "env_python": call.env_python,
            "launch_env": dict(call.launch_env or {}), "effective_seeds": call.effective_seeds,
            "verifier": call.verifier, "inputs": input_sig,
        })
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
            r_src = {tuple(s.split("::", 1)) for s in brd["retracted_sources"]}
            r_ref = {tuple(s.split("::", 1)) for s in brd["retracted_refs"]}
            d_par = {tuple(k.split("::", 1)): v for k, v in brd["derived_parents"].items()}
            d_row = {tuple(k.split("::", 2)): v for k, v in brd["derived_row_parents"].items()}
            check_edges = [
                {"origin_run": cand_run_id, "ref": str(inp["artifact_ref"])}
                for inp in (cand_adm.get("inputs") or ()) if isinstance(inp, Mapping) and inp.get("artifact_ref")
            ] + [
                {"origin_run": cand_run_id, "ref": art.ref} for _n, art in verified_outs
            ] + [
                {"origin_run": self.run_id, "ref": str(e["ref"])} for e in in_list if e.get("ref")
            ]
            rstat, _ = resolve_retraction(check_edges, r_src, r_ref, d_par, derived_row_parents=d_row)
            if rstat != "VALID":
                continue
            # 3. Atomic transaction: serialize idempotency + pre-commit retraction freshness + CAS blob registration!
            prepared_outs = [
                (oname, old_art, self.artifacts.prepare_file(self.artifacts.blob_path(old_art.ref, run_id=cand_run_id)))
                for oname, old_art in verified_outs
            ]
            cur_parents = [{"origin_run": self.run_id, "role": e.get("role"), "ref": str(e["ref"])} for e in in_list if e.get("ref")]
            new_outputs: dict[str, str] = {}
            retracted_concurrently = False
            with self.store.tx():
                if self.store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1", (self.run_id, call_op)).fetchone() is not None:
                    return None
                is_new, existing_res = self.store.begin_idempotent(self.run_id, call_op, req_sha)
                if not is_new and existing_res is not None:
                    return existing_res
                for rr_k, old_head in graph["run_heads"].items():
                    row_h = self.store.conn.execute(
                        "SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind='source.retracted'",
                        (rr_k,),
                    ).fetchone()
                    if row_h and row_h["mx"] is not None and int(row_h["mx"]) > int(old_head):
                        retracted_concurrently = True
                        break
                if retracted_concurrently:
                    # Delete uncompleted idempotency row before trying next candidate
                    self.store.conn.execute("DELETE FROM idempotency WHERE run_id=? AND op_id=? AND response_json IS NULL", (self.run_id, call_op))
                else:
                    for oname, old_art, prep in prepared_outs:
                        new_art = self.artifacts.register_prepared(
                            self.run_id, prep, media_type=old_art.media_type, object_type=old_art.object_type,
                            origin_ref=f"reused:{cand_run_id}:{cand_job_id}:{old_art.ref}",
                        )
                        new_outputs[oname] = new_art.ref
                        self.store.append(
                            self.run_id, "source.derived", "engine",
                            {
                                "origin_run": self.run_id, "ref": new_art.ref,
                                "parent_edges": [*cur_parents, {"origin_run": cand_run_id, "role": "reused_from", "ref": old_art.ref}],
                            },
                            subject_id=new_art.ref,
                        )
                        self.store.append(
                            self.run_id, "job.reused", "engine",
                            {
                                "capability_version": call.capability_version, "science_key": call.science_key,
                                "reused_from_run": cand_run_id, "reused_from_job": cand_job_id,
                                "reused_from_ref": old_art.ref, "output_name": oname, "ref": new_art.ref,
                                "scientific_verdict": cand_comp.get("scientific_verdict"),
                            },
                            subject_id=new_art.ref,
                        )
                    out_res = {
                        "kind": "job",
                        "method": spec.method_id,
                        "job_id": None,
                        "op_id": call_op,
                        "status": "SUCCEEDED",
                        "reused": True,
                        "reused_from_run": cand_run_id,
                        "reused_from_job": cand_job_id,
                        "science_key": call.science_key,
                        "scientific_verdict": cand_comp.get("scientific_verdict"),
                        "env_python": call.env_python,
                        "outputs": new_outputs,
                    }
                    self.store.complete_idempotent(self.run_id, call_op, out_res)
                    return out_res
            if retracted_concurrently:
                continue
        return None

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

        # 1. Built-in 0-GPU deterministic OpenDDE post_filter (accepts inline rows OR CSV/TSV/JSON/XLSX artifact ref!)
        if method in ("post_filter", "post_filter@builtin"):
            if "rows" in p_dict and in_list:
                raise SchemaInvalid("post_filter accepts either params.rows or inputs, not both")
            in_sig = [{"role": e.get("role"), "sha256": self.artifacts.describe(str(e["ref"]), run_id=self.run_id).sha256} for e in in_list if e.get("ref")]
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
                [{"origin_run": self.run_id, "role": selected_edge.get("role"), "ref": str(selected_edge["ref"])}]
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

        call_op = op_id or f"run:{spec.method_id}:{uuid.uuid4().hex[:12]}"
        call = spec.to_bound_call(
            run_id=self.run_id, op_id=call_op, edges=in_list, params=p_dict, ops=ops_dict or None,
            artifacts=self.artifacts, store=self.store, budget_ref=self.budget_ref,
            effective_seeds=effective_seeds,
        )

        # Opt-in cross-run compute reuse for deterministic reusable installed methods (never for live search, heldout_seeds, or free scripts!)
        if want_reuse and spec.source_mode == "installed" and spec.reusable and "heldout_seeds" not in p_dict:
            reused_res = self._try_cross_run_reuse(
                spec=spec, call=call, in_list=in_list, seat_id=seat_id, call_op=call_op, explicit_op_id=op_id
            )
            if reused_res is not None:
                return reused_res

        existed_before_submit = self.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1",
            (self.run_id, call_op),
        ).fetchone() is not None
        job = self.engine.submit(call)
        job = self._launch_with_cpu_spread(job["job_id"], int(call.resolved.cpu_threads))
        if "heldout_seeds" in p_dict:
            with self.store.tx():
                self.store.append(
                    self.run_id, "refold.scheduled", seat_id,
                    {"issue": issue, "job_id": job["job_id"], "search_seeds": parse_seeds(p_dict.get("search_seeds")), "heldout_seeds": effective_seeds},
                    subject_id=job["job_id"],
                )
        out: dict[str, Any] = {
            "kind": "job", "method": spec.method_id, "job_id": job["job_id"], "op_id": call_op,
            "status": job["status"], "science_key": call.science_key, "env_python": call.env_python or sys.executable,
        }
        if want_reuse:
            out["reused"] = False
        if (job.get("exec") or {}).get("cpu_cores"):
            out["cpu_cores"] = list(job["exec"]["cpu_cores"])
        if wait:
            done = self.engine.wait(job["job_id"], timeout_seconds=float(call.resolved.wall_seconds or 60) + 15.0)
            out["status"] = done["status"]
            jdir = Path((done.get("exec") or {}).get("job_dir") or "")
            if jdir.is_dir():
                for lf, key in (("stdout.log", "stdout_tail"), ("stderr.log", "stderr_tail")):
                    lp = jdir / lf
                    if lp.is_file():
                        txt = lp.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
                        if txt:
                            out[key] = txt
            if done.get("completion_ref"):
                comp = self.artifacts.read_json(str(done["completion_ref"]), run_id=self.run_id)
                out["completion_ref"] = done["completion_ref"]
                out["scientific_verdict"] = comp.get("scientific_verdict")
                if "exit_code" in comp:
                    out["exit_code"] = comp.get("exit_code")
                for diag_k in ("timed_out", "cancelled", "guard_abort", "integrity_error", "reason", "cleanup_failed_at_exit", "had_rogue_descendants"):
                    if comp.get(diag_k):
                        out[diag_k] = comp.get(diag_k)
                if (done.get("exec") or {}).get("unknown_reason"):
                    out["unknown_reason"] = done["exec"]["unknown_reason"]
                out["outputs"] = {k: v.get("artifact_ref") for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)}
                # Auto-record source.derived for every job output (skip on idempotent retry so provenance isn't duplicated!)
                if not existed_before_submit and in_list and out["outputs"]:
                    parent_edges = [{"origin_run": self.run_id, "role": e.get("role"), "ref": str(e["ref"])} for e in in_list if e.get("ref")]
                    with self.store.tx():
                        for oref in out["outputs"].values():
                            if oref:
                                self.store.append(self.run_id, "source.derived", seat_id, {"origin_run": self.run_id, "ref": str(oref), "parent_edges": parent_edges}, subject_id=str(oref))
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
                    out_tail = ""
                    err_tail = ""
                    if isinstance(child_res, Mapping):
                        out_tail = str(child_res.get("output_tail") or child_res.get("final_message") or "")[-2000:]
                        err_tail = str(child_res.get("stderr_tail") or "")[-1000:]
                    err_msg = f"{type(err).__name__}: {err}" if err is not None else (st_raw if not ok and st_raw else None)
                    payload_c = {
                        "issue": issue,
                        "seat_id": child_id,
                        "parent": seat_id,
                        "blind": eff_blind,
                        "status": "OK" if ok else "FAILED",
                        "returncode": rc,
                        "output_tail": out_tail,
                        "stderr_tail": err_tail,
                        "error": err_msg,
                    }
                    # Use an independent SQLite WAL connection from the background thread so main-thread tx_depth never collides!
                    with open_store(db_path) as bg_store:
                        with bg_store.tx():
                            ceid = bg_store.append(run_id_local, "subagent.completed", child_id, payload_c, subject_id=child_id)
                            bg_store.enqueue_outbox(f"subagent.completed:{run_id_local}:{child_id}:{ceid}", ceid)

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

                t = threading.Thread(target=_run_bg, name=f"gx-child-{child_id}", daemon=True)
                self._bg_threads[child_id] = t
                t.start()
                res["status"] = "RUNNING"
            else:
                res["child_result"] = self._child_runner(child_id, question, res)
        return res

    def active_background_children(self) -> list[str]:
        alive = [sid for sid, t in list(self._bg_threads.items()) if t.is_alive()]
        for sid in list(self._bg_threads):
            if sid not in alive:
                self._bg_threads.pop(sid, None)
        return alive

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
            submissions = self._get_blind_sandbox().collect_submissions(seat_id, artifacts=self.artifacts, run_id=self.run_id)
            ref_list.extend(s["ref"] for s in submissions)
        with self.store.tx():
            eid = self.store.append(
                self.run_id, "message.sent", seat_id,
                {"issue": issue, "from": seat_id, "to": to, "text": text, "refs": ref_list, "submissions": submissions},
            )
            if hypothesis_id or relation in ("propose", "predict") or prediction is not None:
                self.store.append(
                    self.run_id, "hypothesis.noted", seat_id,
                    {"issue": issue, "id": hypothesis_id or f"hyp:{eid}", "relation": relation or "note", "text": text, "refs": ref_list, "prediction": dict(prediction) if prediction else None},
                )
            if isinstance(observation, Mapping):
                obs_payload = {"issue": issue, **dict(observation)}
                # Automatically attach top-level gx_send(refs=...) into observation.source_edges so retracted refs never slip past R15!
                if ref_list:
                    edges = [dict(e) for e in (obs_payload.get("source_edges") or ()) if isinstance(e, Mapping)]
                    seen_r = {str(e.get("ref") or "") for e in edges}
                    for r in ref_list:
                        if r and r not in seen_r:
                            edges.append({"origin_run": self.run_id, "ref": str(r)})
                            seen_r.add(str(r))
                    obs_payload["source_edges"] = edges
                self.store.append(self.run_id, "observation.recorded", seat_id, obs_payload)
            if to not in ("board", seat_id):
                self.store.enqueue_outbox(f"msg:{self.run_id}:{to}:{eid}", eid)
        return {"event_id": eid, "to": to, "refs": ref_list, "submissions": submissions}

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
        return publish_milestone(
            self.store, self.artifacts, self.run_id,
            issue=issue, report=report, refs=list(refs or ()), actor=seat_id, final=final,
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
