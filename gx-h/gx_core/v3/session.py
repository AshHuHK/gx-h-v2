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

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request
import uuid

from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.store import Store, canonical_sha256, strict_json_dumps, strict_json_loads
from .blind import BlindSandbox
from .catalog import MethodSpec, UnifiedCatalog
from .evidence import fold, publish_milestone, run_post_filter, scan_all_events, validate_post_refold_seeds

CLASH_HTTP_PROXY = "http://127.0.0.1:7890"
MAX_TOOL_SCHEMA_BYTES = 6144

_EDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"role": {"type": "string"}, "ref": {"type": "string"}, "output": {"type": "string"}},
    "required": ["role", "ref"],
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
        "description": "委派子代理或开设模块（仅显式 blind=true 时启用物理盲审隔离）",
        "inputSchema": _obj({
            "question": {"type": "string"},
            "kind": {"type": "string", "enum": ["module", "subagent"], "default": "subagent"},
            "module_id": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "blind": {"type": "boolean", "default": False},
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


def _default_proxy_fetch(url: str) -> tuple[bytes, str]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SchemaInvalid(f"unsupported fetch url: {url!r}")
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        proxy = os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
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
        self._child_runner = child_runner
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
                    self._seats[mid] = {"seat_id": mid, "kind": "module", "module_id": mid, "blind": eff_blind, "parent": ev.get("actor"), "allowed_refs": list(p.get("refs") or ())}
            elif k == "subagent.spawned":
                sid = str(p.get("seat_id") or "")
                if sid:
                    pmod = p.get("module_id")
                    eff_blind = bool(p.get("blind") or (pmod and self._modules.get(str(pmod), {}).get("blind")))
                    self._seats[sid] = {"seat_id": sid, "kind": "subagent", "module_id": pmod, "blind": eff_blind, "parent": p.get("parent"), "allowed_refs": list(p.get("refs") or ())}

    def _seat(self, seat_id: str) -> dict[str, Any]:
        self._sync_seats()
        seat = self._seats.get(seat_id)
        if seat is None:
            raise ScopeDenied(f"unknown seat_id: {seat_id}")
        return seat

    def close(self) -> None:
        if self._blind is not None:
            self._blind.cleanup()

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
            res = self._get_blind_sandbox().exec_command(seat_id, command, timeout_seconds=timeout_seconds)
            with self.store.tx():
                self.store.append(self.run_id, "exec.completed", seat_id, {"blind": True, "returncode": res["returncode"]})
            return res

        run_cwd = (self.work_dir / cwd).resolve() if cwd else self.work_dir
        out_dir = self.work_dir / "out"
        out_dir.mkdir(exist_ok=True)
        before = {p.relative_to(out_dir).as_posix(): (p.stat().st_mtime_ns, p.stat().st_size) for p in out_dir.rglob("*") if p.is_file()}

        env = {
            **os.environ,
            "GX_WORK_DIR": str(self.work_dir),
            "GX_OUT_DIR": str(out_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(["/bin/sh", "-c", command], cwd=str(run_cwd), env=env, capture_output=True, text=True, timeout=timeout_seconds)

        # Auto-seal any new or modified files written into work/out/!
        sealed: list[dict[str, Any]] = []
        for p in sorted(out_dir.rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(out_dir).as_posix()
            sig = (p.stat().st_mtime_ns, p.stat().st_size)
            if before.get(rel) != sig:
                mt = "application/json" if p.suffix.lower() == ".json" else ("text/plain" if p.suffix.lower() in (".txt", ".csv", ".tsv", ".md", ".py", ".fasta", ".a3m") else "application/octet-stream")
                art = self.artifacts.seal(self.run_id, p.read_bytes(), media_type=mt, object_type="gx.work_output/1", origin_ref=f"exec:{seat_id}")
                sealed.append({"path": f"out/{rel}", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes})

        with self.store.tx():
            self.store.append(
                self.run_id, "exec.completed", seat_id,
                {"command": command[:500], "cwd": str(run_cwd), "returncode": proc.returncode, "sealed_outputs": sealed},
            )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout[-8000:],
            "stderr": proc.stderr[-4000:],
            "sealed_outputs": sealed,
        }

    # ------------------------------------------------------------ 2. gx_fetch
    def gx_fetch(self, url: str, *, output: str | None = None, seat_id: str = "lead") -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            raise ScopeDenied("blind=True seat cannot access network via gx_fetch")
        data, media_type = self._fetch_transport(url)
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
                {"origin_run": self.run_id, "source_id": src_id, "ref": art.ref, "sha256": art.sha256, "url": url},
                subject_id=art.ref,
            )
        return {"ref": art.ref, "source_id": src_id, "sha256": art.sha256, "bytes": art.bytes, "media_type": media_type, "path": saved_path}

    # ------------------------------------------------------------ 3. gx_find
    def gx_find(self, *, query: str | None = None, kind: str | None = None, ref: str | None = None, seat_id: str = "lead") -> dict[str, Any]:
        seat = self._seat(seat_id)
        if seat["blind"]:
            info = self._get_blind_sandbox()._seats.get(seat_id) or {}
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
            # 2. Artifact lookup + direct content preview!
            art = self.artifacts.describe(ref, run_id=self.run_id)
            raw = self.artifacts.read_bytes(ref, run_id=self.run_id)
            preview: Any = None
            if len(raw) <= 32_768:
                try:
                    preview = json.loads(raw.decode("utf-8"))
                except Exception:
                    try:
                        preview = raw.decode("utf-8")[:4000]
                    except UnicodeDecodeError:
                        preview = f"<binary {len(raw)} bytes>"
            else:
                preview = f"<large artifact {len(raw)} bytes; blob={self.artifacts.blob_path(ref, run_id=self.run_id)}>"
            return {
                "kind": "artifact", "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes,
                "media_type": art.media_type, "object_type": art.object_type,
                "blob_path": str(self.artifacts.blob_path(ref, run_id=self.run_id)),
                "preview": preview,
            }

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

        in_list = [dict(e) for e in (inputs or ())]
        p_dict = dict(params or {})
        ops_dict = dict(ops or {})

        # 1. Built-in 0-GPU deterministic OpenDDE post_filter
        if method == "post_filter":
            res = run_post_filter(
                p_dict["rows"],
                criteria_version=str(p_dict["criteria_version"]),
                metric=str(p_dict["metric"]),
                threshold=float(p_dict["threshold"]),
                direction=str(p_dict.get("direction", "le")),
                id_field=str(p_dict.get("id_field", "id")),
                missing_rule=str(p_dict.get("missing_rule", "exclude")),
                post_hoc=bool(p_dict.get("post_hoc", False)),
                prior_criteria_version=p_dict.get("prior_criteria_version"),
            )
            with self.store.tx():
                eid = self.store.append(self.run_id, "filter.applied", seat_id, {"issue": issue, **res})
            return {"kind": "post_filter", "event_id": eid, **res}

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
            effective_seeds = validate_post_refold_seeds(p_dict.get("search_seeds") or (), p_dict["heldout_seeds"])
        elif "seeds" in p_dict:
            effective_seeds = [int(s) for s in p_dict["seeds"]]

        call_op = op_id or f"run:{spec.method_id}:{uuid.uuid4().hex[:12]}"
        call = spec.to_bound_call(
            run_id=self.run_id, op_id=call_op, edges=in_list, params=p_dict, ops=ops_dict,
            artifacts=self.artifacts, store=self.store, budget_ref=self.budget_ref,
            effective_seeds=effective_seeds,
        )
        job = self.engine.submit(call)
        job = self.engine.launch(job["job_id"], owner="host")
        if "heldout_seeds" in p_dict:
            with self.store.tx():
                self.store.append(
                    self.run_id, "refold.scheduled", seat_id,
                    {"issue": issue, "job_id": job["job_id"], "search_seeds": list(p_dict.get("search_seeds") or ()), "heldout_seeds": effective_seeds},
                    subject_id=job["job_id"],
                )
        out: dict[str, Any] = {"kind": "job", "method": spec.method_id, "job_id": job["job_id"], "op_id": call_op, "status": job["status"], "science_key": call.science_key}
        if wait:
            done = self.engine.wait(job["job_id"], timeout_seconds=float(call.resolved.wall_seconds or 60) + 15.0)
            out["status"] = done["status"]
            if done.get("completion_ref"):
                comp = self.artifacts.read_json(str(done["completion_ref"]), run_id=self.run_id)
                out["completion_ref"] = done["completion_ref"]
                out["scientific_verdict"] = comp.get("scientific_verdict")
                out["outputs"] = {k: v.get("artifact_ref") for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)}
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

        res: dict[str, Any] = {"seat_id": child_id, "kind": kind, "blind": eff_blind, "event_id": eid, "sandbox": sandbox_info}
        # If a live AgentLoop child runner is attached, actually run the child agent and return its result!
        if self._child_runner is not None:
            res["child_result"] = self._child_runner(child_id, question, res)
        return res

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
            submissions = self._get_blind_sandbox().collect_submissions(seat_id, artifacts=self.artifacts, run_id=self.run_id)
            ref_list.extend(s["ref"] for s in submissions)
        with self.store.tx():
            eid = self.store.append(
                self.run_id, "message.sent", seat_id,
                {"issue": issue, "from": seat_id, "to": to, "text": text, "refs": ref_list, "submissions": submissions},
            )
            if to == "board" or hypothesis_id or relation or prediction:
                self.store.append(
                    self.run_id, "hypothesis.noted", seat_id,
                    {"issue": issue, "id": hypothesis_id or f"hyp:{eid}", "relation": relation or "note", "text": text, "refs": ref_list, "prediction": dict(prediction) if prediction else None},
                )
            if isinstance(observation, Mapping):
                self.store.append(self.run_id, "observation.recorded", seat_id, {"issue": issue, **dict(observation)})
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
