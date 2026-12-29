"""Gate 1 dispatch, detached minimal runner, Gate 2 atomic settlement & recovery for GX v2."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

_MIN_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
}

# ------------------------------------------------ standalone detached runner (-I -B)

def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    raw = json.dumps(dict(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dfd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _runner_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown-boot"


def _runner_inventory(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in filenames:
            full = base / name
            if os.path.islink(full) or not stat.S_ISREG(os.lstat(full).st_mode):
                continue
            h, total = hashlib.sha256(), 0
            with full.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    h.update(chunk)
                    total += len(chunk)
            out[full.relative_to(root).as_posix()] = {"bytes": total, "sha256": h.hexdigest()}
    return out


def _subreaper_children(runner_pid: int) -> list[int]:
    """Find any remaining direct children of runner (catches detached grandchildren adopted via subreaper)."""
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if pid == runner_pid:
            continue
        try:
            text = (entry / "stat").read_text(encoding="utf-8")
            tail = text.rsplit(") ", 1)
            if len(tail) == 2:
                fields = tail[1].split()
                if len(fields) >= 2 and int(fields[1]) == runner_pid:
                    found.append(pid)
        except OSError:
            continue
    return found


def _load_resource_guard():
    rg_path = Path(__file__).resolve().parents[1] / "jobs" / "resource_guard.py"
    spec = importlib.util.spec_from_file_location("_gx_v2_resource_guard", rg_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _runner_execute(job_dir: Path) -> int:
    rg = _load_resource_guard()
    rg.enable_subreaper()
    spec = json.loads((job_dir / "spec.json").read_text(encoding="utf-8"))
    runner_pid = os.getpid()
    runner_started = rg.parse_stat(Path(f"/proc/{runner_pid}/stat").read_text())["start_ticks"]
    boot_id = _runner_boot_id()
    _atomic_write_json(
        job_dir / "runner.json",
        {"job_id": spec["job_id"], "runner_pid": runner_pid, "runner_started": runner_started, "boot_id": boot_id},
    )
    out_dir = job_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    if (job_dir / "cancel.req").exists():
        _atomic_write_json(job_dir / "outcome.json", {
            "job_id": spec["job_id"], "runner_pid": runner_pid, "runner_started": runner_started, "boot_id": boot_id,
            "started": False, "cancelled": True, "timed_out": False, "exit_code": None, "wall_seconds_used": 0.0,
            "observed_pids": [],
            "cleanup": {"proven_gone": True, "survivors": [], "zombies": [], "had_descendants": False}, "staged_inventory": {},
        })
        return 0

    policy = spec["guard_policy"]
    child_env = {
        **_MIN_ENV, "HOME": str(job_dir / "home"), "TMPDIR": str(job_dir / "tmp"),
        "OMP_NUM_THREADS": str(policy["cpu_threads"]), "MKL_NUM_THREADS": str(policy["cpu_threads"]),
        "OPENBLAS_NUM_THREADS": str(policy["cpu_threads"]),
    }
    child_env.update(spec.get("launch_env") or {})
    child_env.update(policy.get("required_env") or {})
    if spec.get("gpu_uuid"):
        child_env["CUDA_VISIBLE_DEVICES"] = str(spec["gpu_uuid"])

    t0 = time.monotonic()
    started_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    parent_pid = os.getpid()

    def _preexec():
        os.setsid()
        rg.before_exec(parent_pid, policy)

    with (job_dir / "stdout.log").open("wb") as out_fh, (job_dir / "stderr.log").open("wb") as err_fh:
        proc = subprocess.Popen(
            list(spec["argv"]), shell=False, stdin=subprocess.DEVNULL, stdout=out_fh, stderr=err_fh,
            cwd=str(spec.get("cwd") or job_dir / "work"), env=child_env, preexec_fn=_preexec,
        )
        tool_pid = proc.pid
        tool_started = rg.child_start_ticks(tool_pid)
        observed_pids: set[int] = {tool_pid}
        _atomic_write_json(job_dir / "status.json", {
            "job_id": spec["job_id"], "state": "RUNNING", "runner_pid": runner_pid, "runner_started": runner_started,
            "boot_id": boot_id, "tool_pid": tool_pid, "tool_started": tool_started, "pgid": tool_pid, "tool_started_at": started_iso,
        })
        timeout_s, timed_out, cancelled, guard_abort = float(spec["timeout_seconds"]), False, False, None
        max_rss = policy.get("max_group_rss_bytes")
        while os.waitid(os.P_PID, tool_pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            if (job_dir / "cancel.req").exists():
                cancelled = True
                break
            if time.monotonic() - t0 >= timeout_s:
                timed_out = True
                break
            try:
                sample = rg.group_sample(tool_pid, maximum=policy["max_members"])
                for item in sample.get("members", ()) + sample.get("zombies", ()):
                    observed_pids.add(int(item["pid"]))
                if max_rss is not None and sample["rss_bytes"] > max_rss:
                    guard_abort = "group_rss_exceeded"
                    break
            except Exception:
                pass
            time.sleep(0.05)

        status_word, _usage, cleanup = rg.finish_owned_group(
            tool_pid, tool_started, policy, terminate=(cancelled or timed_out or guard_abort is not None), grace=2.0
        )
        exit_code = os.waitstatus_to_exitcode(status_word)
        proc.returncode = exit_code
        for p in cleanup.get("reaped") or ():
            observed_pids.add(int(p))
        for item in (cleanup.get("survivors") or ()) + (cleanup.get("zombies") or ()):
            observed_pids.add(int(item["pid"]))

        # Catch any detached grandchildren adopted by PR_SET_CHILD_SUBREAPER outside tool's pgid.
        adopted = _subreaper_children(runner_pid)
        if adopted:
            cleanup["had_descendants"] = True
            for cpid in adopted:
                observed_pids.add(cpid)
                try:
                    os.kill(cpid, signal.SIGKILL)
                except OSError:
                    pass
            end_reap = time.monotonic() + min(5.0, float(policy.get("cleanup_timeout_seconds", 5.0)))
            while time.monotonic() < end_reap:
                while True:
                    try:
                        rpid, _ = os.waitpid(-1, os.WNOHANG)
                    except ChildProcessError:
                        break
                    if not rpid:
                        break
                    observed_pids.add(int(rpid))
                    cleanup.setdefault("reaped", []).append(int(rpid))
                if not _subreaper_children(runner_pid):
                    break
                time.sleep(0.05)
            rem = _subreaper_children(runner_pid)
            if rem:
                cleanup["proven_gone"] = False
                cleanup.setdefault("survivors", []).extend({"pid": p} for p in rem)

        wall_used = round(max(0.0, time.monotonic() - t0), 4)
        inv = _runner_inventory(out_dir) if cleanup.get("proven_gone") else {}
        _atomic_write_json(job_dir / "outcome.json", {
            "job_id": spec["job_id"], "runner_pid": runner_pid, "runner_started": runner_started, "boot_id": boot_id,
            "tool_pid": tool_pid, "tool_started": tool_started, "pgid": tool_pid, "started": True,
            "tool_started_at": started_iso, "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "wall_seconds_used": wall_used, "exit_code": exit_code, "timed_out": timed_out, "cancelled": cancelled,
            "guard_abort": guard_abort, "observed_pids": sorted(observed_pids),
            "cleanup": cleanup, "staged_inventory": inv,
        })
    return 0


def _detach_launcher(job_dir: Path) -> int:
    claim = job_dir / "launch.claim"
    payload = json.dumps({"mode": "LAUNCH", "pid": os.getpid()}, sort_keys=True).encode("utf-8") + b"\n"
    try:
        fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        print(json.dumps({"error": "already_claimed_or_fenced"}))
        return 3
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(str(job_dir), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)

    with (job_dir / "runner_stderr.log").open("wb") as rerr:
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--runner", str(job_dir)],
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=rerr,
            cwd="/", start_new_session=True, close_fds=True, env=dict(_MIN_ENV),
        )
    deadline, runner_json = time.monotonic() + 15.0, job_dir / "runner.json"
    while time.monotonic() < deadline:
        if runner_json.exists():
            try:
                rec = json.loads(runner_json.read_text(encoding="utf-8"))
                if rec.get("runner_pid") == child.pid and rec.get("runner_started"):
                    print(json.dumps(rec, sort_keys=True))
                    return 0
            except (OSError, ValueError):
                pass
        if child.poll() is not None and not runner_json.exists():
            print(json.dumps({"error": f"runner_exited_{child.returncode}"}))
            return 4
        time.sleep(0.02)
    print(json.dumps({"error": "runner_ack_timeout"}))
    return 5


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--detach":
        raise SystemExit(_detach_launcher(Path(sys.argv[2])))
    if len(sys.argv) == 3 and sys.argv[1] == "--runner":
        raise SystemExit(_runner_execute(Path(sys.argv[2])))
    raise SystemExit(1)


# ----------------------------------------------------------- host compute engine

from .. import config
from ..capabilities import procs
from ..domain import clock, ids
from ..errors import (
    ApprovalRequired,
    ArtifactHashMismatch,
    HoldActive,
    IdempotencyConflict,
    IllegalTransition,
    OutcomeUnknown,
    ResourceDenied,
    SchemaInvalid,
)
from ..jobs import resource_guard
from .artifacts import ArtifactStore, NamedInputEdge
from .budgets import BudgetLedger, clean_amount
from .gpu_allocator import GpuAllocator, try_fence_launch
from .ops_policy import ResolvedResources, _effective_cpu_cap
from .store import Store, canonical_sha256, strict_json_dumps, strict_json_loads
from .verifier import ReadOnlyVerifierContext, VerifierRegistry, assess

TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})


@dataclass(frozen=True)
class BoundCall:
    run_id: str
    op_id: str
    capability_version: str
    argv_template: Sequence[str]
    inputs: Sequence[NamedInputEdge]
    resolved: ResolvedResources
    science_key: str
    budget_ref: str
    params: Mapping[str, Any] = ()  # type: ignore[assignment]
    effective_seeds: Any = None
    expected_outputs: Sequence[str] = ()
    output_types: Mapping[str, str] = ()  # type: ignore[assignment]
    launch_env: Mapping[str, str] | None = None
    cwd: str | None = None
    verifier: Mapping[str, Any] | None = None
    actor: str = "host"
    env_python: str = sys.executable
    entry_script: str | None = None


class ComputeEngine:
    """Gate 1 submission/launch and Gate 2 verification/settlement/recovery engine."""

    def __init__(
        self, store: Store, artifacts: ArtifactStore, budgets: BudgetLedger, jobs_root: Path | str,
        *, gpu_allocator: GpuAllocator | None = None, verifier_registry: VerifierRegistry | None = None,
        limits_provider: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self.artifacts = artifacts
        self.budgets = budgets
        self.jobs_root = Path(jobs_root)
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.gpu_allocator = gpu_allocator
        self.verifier_registry = verifier_registry
        self._limits_provider = limits_provider or config.limits

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_root / job_id

    def _require_outside_tx(self, op_name: str) -> None:
        if self.store._tx_depth > 0 or self.store.conn.in_transaction:
            raise IllegalTransition(f"{op_name} must execute outside an open store transaction")

    def get_job(self, job_id: str) -> dict[str, Any]:
        row = self.store.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown job_id: {job_id}")
        return {
            "job_id": row["job_id"], "run_id": row["run_id"], "op_id": row["op_id"],
            "attempt_id": int(row["attempt_id"]), "status": row["status"],
            "science_key": row["science_key"], "ops_sha": row["ops_sha"],
            "resources": strict_json_loads(row["resources_json"], require_object=True),
            "exec": strict_json_loads(row["exec_json"], require_object=True),
            "admission_ref": row["admission_ref"], "completion_ref": row["completion_ref"],
        }

    def _verify_upstream_edge(self, run_id: str, edge: NamedInputEdge, art_sha: str) -> None:
        """Verify multi-output edge binding against upstream job completion (ref + output + sha)."""
        if not edge.source_ref:
            return
        row = self.store.conn.execute(
            "SELECT run_id, status, completion_ref FROM jobs WHERE job_id=?", (edge.source_ref,)
        ).fetchone()
        if row is None:
            return
        if row["run_id"] != run_id or not row["completion_ref"]:
            raise SchemaInvalid(f"input slot {edge.role}[{edge.seq}] references uncompleted/foreign job {edge.source_ref}")
        comp = self.artifacts.read_json(row["completion_ref"], run_id=run_id)
        outputs = comp.get("outputs") if isinstance(comp, Mapping) else {}
        if not isinstance(outputs, Mapping):
            raise SchemaInvalid(f"upstream job {edge.source_ref} completion lacks outputs map")
        if edge.output is not None:
            meta = outputs.get(edge.output)
            if not isinstance(meta, Mapping):
                raise SchemaInvalid(f"input slot {edge.role}[{edge.seq}] names absent output {edge.output!r} on {edge.source_ref}")
            if meta.get("artifact_ref") != edge.ref or meta.get("sha256") != art_sha:
                raise SchemaInvalid(
                    f"misbound input slot {edge.role}[{edge.seq}]: output {edge.output!r} on {edge.source_ref} "
                    f"expects ref={meta.get('artifact_ref')} sha={meta.get('sha256')}, got ref={edge.ref} sha={art_sha}"
                )
        else:
            matches = [k for k, m in outputs.items() if isinstance(m, Mapping) and m.get("artifact_ref") == edge.ref and m.get("sha256") == art_sha]
            if len(matches) != 1:
                raise SchemaInvalid(f"input slot {edge.role}[{edge.seq}] ref={edge.ref} does not uniquely match outputs of {edge.source_ref}")

    def _check_live_policy(self, resources: Mapping[str, Any]) -> None:
        """Re-check live site holds, switches, CPU and GPU ceilings without mutating frozen snapshot."""
        lim = dict(self._limits_provider())
        cap = str(resources.get("capability_version") or "")
        holds = [h for h in lim.get("holds", []) if h.get("scope") in (None, "*", cap)]
        if holds:
            raise HoldActive(f"hold active at launch: {holds[0].get('id', '?')}", details={"holds": holds})
        max_threads, cpu_rule = _effective_cpu_cap(lim["cpu"])
        if int(resources["cpu_threads"]) > max_threads:
            raise ResourceDenied(f"needs {resources['cpu_threads']} threads; {cpu_rule} is {max_threads}")
        gpu = resources.get("gpu")
        if gpu is not None:
            sw = (lim.get("switches") or {}).get("gpu_jobs")
            if not isinstance(sw, Mapping) or sw.get("value") is not True:
                raise ApprovalRequired("switch 'gpu_jobs' is off at launch", details={"switch": "gpu_jobs"})
            if not config.scope_permitted(sw.get("scope"), gpu.get("scope")):
                raise ApprovalRequired(f"switch 'gpu_jobs' denies scope {gpu.get('scope')!r} at launch", details={"switch": "gpu_jobs"})
            gpu_lim = lim.get("gpu") or {}
            if int(gpu["memory_mib"]) > int(gpu_lim["max_self_memory_mib"]):
                raise ResourceDenied("exceeds live gpu.max_self_memory_mib", details={"rule": "gpu.max_self_memory_mib"})
            max_wall = int(gpu_lim["max_wall_minutes"]) * 60
            if int(resources["wall_seconds"]) > max_wall:
                raise ResourceDenied(f"wall_seconds {resources['wall_seconds']}s exceeds live ceiling {max_wall}s", details={"rule": "gpu.max_wall_minutes"})

    def submit(
        self, call: BoundCall, *, attempt_id: int = 1, coordinator_lease: tuple[str, int] | None = None
    ) -> dict[str, Any]:
        """Validate inputs & upstream bindings out-of-lock, then commit atomically."""
        params_dict = dict(call.params) if isinstance(call.params, Mapping) else {}
        out_types = dict(call.output_types) if isinstance(call.output_types, Mapping) else {}
        verifier_doc = dict(call.verifier) if call.verifier else None
        frozen_inputs, seen_slots = [], set()
        for edge in call.inputs:
            slot_key = (edge.role, int(edge.seq))
            if slot_key in seen_slots:
                raise SchemaInvalid(f"duplicate input edge slot {slot_key}")
            seen_slots.add(slot_key)
            art = self.artifacts.verify(edge.ref, run_id=call.run_id)
            self._verify_upstream_edge(call.run_id, edge, art.sha256)
            frozen_inputs.append({
                "role": edge.role, "seq": int(edge.seq), "artifact_ref": art.ref, "sha256": art.sha256,
                "bytes": art.bytes, "output": edge.output, "origin": edge.origin,
                "source_ref": edge.source_ref, "object_type": art.object_type,
            })
        # Validate argv slot bindings before committing (zero dispatch on ambiguous multi-seq roles!).
        self._render_argv(
            {"argv_template": list(call.argv_template), "params": params_dict, "env_python": call.env_python, "entry_script": call.entry_script},
            [{**item, "staged_path": f"/staged/{item['role']}/{item['seq']}"} for item in frozen_inputs],
            Path("/staged/out"),
        )

        science_req = {
            "capability_version": call.capability_version, "inputs": frozen_inputs, "params": params_dict,
            "effective_seeds": call.effective_seeds, "science_key": call.science_key,
            "expected_outputs": list(call.expected_outputs), "argv_template": list(call.argv_template),
            "verifier": verifier_doc,
        }
        req_sha = canonical_sha256({**science_req, "ops_sha": call.resolved.ops_sha, "budget_ref": call.budget_ref})
        job_id = ids.new_id("job")
        admission_doc = {
            "schema": "gx.v2.admission/1", "job_id": job_id, "run_id": call.run_id, "op_id": call.op_id,
            "attempt_id": int(attempt_id), "capability_version": call.capability_version,
            "package_id": call.resolved.package_id, "package_version": call.resolved.package_version,
            "package_sha": call.resolved.package_sha, "science_key": call.science_key,
            "ops_sha": call.resolved.ops_sha, "resources": call.resolved.to_dict(), "inputs": frozen_inputs,
            "params": params_dict, "effective_seeds": call.effective_seeds,
            "expected_outputs": list(call.expected_outputs), "output_types": out_types,
            "argv_template": list(call.argv_template), "env_python": call.env_python,
            "entry_script": call.entry_script, "launch_env": dict(call.launch_env or {}),
            "cwd": call.cwd, "verifier": verifier_doc,
        }
        prepared_adm = self.artifacts.prepare_bytes(strict_json_dumps(admission_doc).encode("utf-8"))
        exec_init: dict[str, Any] = {"job_dir": str(self.job_dir(job_id)), "budget_ref": call.budget_ref, "cancel_requested": False}

        with self.store.tx():
            if coordinator_lease is not None:
                self.store.assert_coordinator_lease(call.run_id, coordinator_lease[0], coordinator_lease[1])
            if (run_st := self.store.get_run(call.run_id)["status"]) != "ACTIVE":
                raise IllegalTransition(f"cannot submit job on run in status {run_st}")
            if attempt_id == 1:
                is_new, existing = self.store.begin_idempotent(call.run_id, call.op_id, req_sha)
                if not is_new and existing is not None:
                    return self.get_job(existing["job_id"])
            else:
                prev = self.store.conn.execute(
                    "SELECT status, attempt_id, science_key, admission_ref FROM jobs "
                    "WHERE run_id=? AND op_id=? ORDER BY attempt_id DESC LIMIT 1",
                    (call.run_id, call.op_id),
                ).fetchone()
                if prev is None or prev["status"] not in TERMINAL_STATUSES or int(attempt_id) != int(prev["attempt_id"]) + 1:
                    raise IllegalTransition(f"invalid retry attempt_id={attempt_id} for op_id={call.op_id!r}")
                prev_adm = self.artifacts.read_json(prev["admission_ref"], run_id=call.run_id)
                prev_sci = {
                    "capability_version": prev_adm["capability_version"], "inputs": prev_adm["inputs"],
                    "params": prev_adm["params"], "effective_seeds": prev_adm["effective_seeds"],
                    "science_key": prev_adm["science_key"], "expected_outputs": prev_adm["expected_outputs"],
                    "argv_template": prev_adm["argv_template"], "verifier": prev_adm["verifier"],
                }
                if canonical_sha256(prev_sci) != canonical_sha256(science_req):
                    raise IdempotencyConflict(f"retry attempt {attempt_id} for op_id={call.op_id!r} altered scientific request")

            adm_ref = self.artifacts.register_prepared(
                call.run_id, prepared_adm, media_type="application/json", object_type="gx.v2.admission/1", origin_ref=job_id
            )
            self.store.conn.execute(
                "INSERT INTO jobs(job_id, run_id, op_id, attempt_id, status, science_key, ops_sha, "
                "resources_json, exec_json, admission_ref, completion_ref) "
                "VALUES (?, ?, ?, ?, 'CREATED', ?, ?, ?, ?, ?, NULL)",
                (
                    job_id, call.run_id, call.op_id, int(attempt_id), call.science_key, call.resolved.ops_sha,
                    strict_json_dumps(call.resolved.to_dict()), strict_json_dumps(exec_init), adm_ref.ref,
                ),
            )
            res = self.budgets.reserve(call.budget_ref, job_id, call.resolved.budget_amounts)
            exec_init["reservation_ref"] = res["reservation_ref"]
            self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(exec_init), job_id))
            self.store.append(
                call.run_id, "job.admitted", call.actor,
                {"job_id": job_id, "op_id": call.op_id, "attempt_id": int(attempt_id), "admission_ref": adm_ref.ref,
                 "reservation_ref": res["reservation_ref"], "ops_sha": call.resolved.ops_sha, "science_key": call.science_key},
                subject_id=job_id,
            )
            if attempt_id == 1:
                self.store.complete_idempotent(call.run_id, call.op_id, {"job_id": job_id, "attempt_id": 1})
        return self.get_job(job_id)

    def _render_argv(self, admission: Mapping[str, Any], staged_inputs: list[dict[str, Any]], out_dir: Path) -> list[str]:
        by_role: dict[str, list[dict[str, Any]]] = {}
        for item in staged_inputs:
            by_role.setdefault(item["role"], []).append(item)
        for items in by_role.values():
            items.sort(key=lambda x: int(x["seq"]))
        values: dict[str, str] = {
            "env.python": str(admission.get("env_python") or sys.executable),
            "entry_script": str(admission.get("entry_script") or ""),
            "out.dir": str(out_dir),
            **{f"param.{k}": str(v) for k, v in (admission.get("params") or {}).items()},
        }
        ambiguous_roles: set[str] = set()
        for role, items in by_role.items():
            for it in items:
                values[f"in.{role}.{int(it['seq'])}"] = it["staged_path"]
            if len(items) == 1:
                values[f"in.{role}"] = items[0]["staged_path"]
            else:
                ambiguous_roles.add(role)
        out = []
        for tok in admission["argv_template"]:
            for role in ambiguous_roles:
                if f"{{in.{role}}}" in tok:
                    raise SchemaInvalid(f"ambiguous multi-seq input slot {role!r}; bind explicitly via {{in.{role}.<seq>}}")
            for k, v in values.items():
                tok = tok.replace("{" + k + "}", v)
            out.append(tok)
        return out

    def launch(
        self, job_id: str, *, owner: str = "host", ttl_seconds: float = 60.0,
        gpu_opts: Mapping[str, Any] | None = None, fault_hooks: Mapping[str, Callable[..., Any]] | None = None,
    ) -> dict[str, Any]:
        """Re-check live policy & run state, claim CREATED->SUBMITTING, reserve GPU, detach runner."""
        self._require_outside_tx("launch")
        hooks = dict(fault_hooks or {})
        lease = self.store.claim_job_lease(job_id, owner, ttl_seconds)
        job = self.get_job(job_id)
        if job["status"] in (*TERMINAL_STATUSES, "RUNNING"):
            return job
        if job["exec"].get("cancel_requested"):
            raise IllegalTransition(f"cannot launch job {job_id}: cancel was requested")
        if (run_st := self.store.get_run(job["run_id"])["status"]) != "ACTIVE":
            raise IllegalTransition(f"cannot launch job {job_id} on run in status {run_st}")
        self._check_live_policy(job["resources"])

        with self.store.tx():
            self.store.assert_job_lease(job_id, owner, lease["epoch"])
            if self.store.get_run(job["run_id"])["status"] != "ACTIVE":
                raise IllegalTransition(f"run {job['run_id']} is not ACTIVE at launch")
            cur_job = self.get_job(job_id)
            if cur_job["exec"].get("cancel_requested"):
                raise IllegalTransition(f"cannot launch job {job_id}: cancel was requested")
            if self.store.conn.execute("UPDATE jobs SET status='SUBMITTING' WHERE job_id=? AND status='CREATED'", (job_id,)).rowcount != 1:
                if cur_job["status"] in ("SUBMITTING", "RUNNING", *TERMINAL_STATUSES):
                    return cur_job
                raise IllegalTransition(f"cannot launch job {job_id} from {cur_job['status']}")

        jdir = Path(job["exec"]["job_dir"])
        admission = self.artifacts.read_json(job["admission_ref"], run_id=job["run_id"])
        for sub in ("in", "out", "home", "tmp", "work"):
            (jdir / sub).mkdir(parents=True, exist_ok=True)
        edges = [
            NamedInputEdge(i["role"], i["artifact_ref"], i.get("output"), int(i.get("seq", 0)), i.get("origin", "explicit"), i.get("source_ref"))
            for i in admission["inputs"]
        ]
        argv = self._render_argv(admission, self.artifacts.stage(edges, jdir / "in", run_id=job["run_id"]), jdir / "out")
        res = job["resources"]
        gpu_slot: dict[str, Any] | None = None
        if res.get("gpu") is not None:
            if self.gpu_allocator is None:
                raise IllegalTransition("GPU job requires a configured GpuAllocator")
            gopts = dict(gpu_opts or {})
            exp_gpu = (res.get("guard_policy") or {}).get("expected_gpu")
            frozen_uuid = exp_gpu.get("uuid") if isinstance(exp_gpu, Mapping) else None
            opt_uuid = gopts.get("expected_uuid")
            if frozen_uuid and opt_uuid and frozen_uuid != opt_uuid:
                raise ResourceDenied(f"GPU expected_uuid conflict: frozen {frozen_uuid} vs {opt_uuid}")
            gpu_slot = self.gpu_allocator.acquire(
                job_id, int(res["gpu"]["memory_mib"]),
                max_slots=int(gopts.get("max_slots", 3)),
                min_free_mib=int(gopts.get("min_free_mib", res["guard_policy"]["gpu_min_free_mib"])),
                exclusive=bool(gopts.get("exclusive", False)),
                expected_uuid=frozen_uuid or opt_uuid,
                owner_meta={"project_db": str(self.store.path), "run_id": job["run_id"], "attempt_id": job["attempt_id"], "job_dir": str(jdir)},
            )
            with self.store.tx():
                self.store.assert_job_lease(job_id, owner, lease["epoch"])
                ex = self.get_job(job_id)["exec"]
                ex["gpu_slot"] = {"uuid": gpu_slot["uuid"], "slot": gpu_slot["slot"], "token": gpu_slot["token"], "mib": gpu_slot["mib"]}
                self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(ex), job_id))
            if "after_gpu_acquire" in hooks:
                hooks["after_gpu_acquire"](job_id, gpu_slot)

        _atomic_write_json(jdir / "spec.json", {
            "job_id": job_id, "run_id": job["run_id"], "argv": argv, "cwd": admission.get("cwd") or str(jdir / "work"),
            "launch_env": admission.get("launch_env") or {}, "timeout_seconds": int(res["wall_seconds"]),
            "guard_policy": res["guard_policy"], "gpu_uuid": gpu_slot["uuid"] if gpu_slot else None,
        })
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--detach", str(jdir)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, cwd="/", env=dict(_MIN_ENV),
        )
        if "after_fork_drop_ack" in hooks:
            hooks["after_fork_drop_ack"](job_id, jdir)
        try:
            ack = json.loads((done.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            ack = {}
        if done.returncode != 0 or not isinstance(ack.get("runner_pid"), int) or not ack.get("runner_started"):
            raise OutcomeUnknown(f"launcher exited {done.returncode} without ACK for {job_id}: {done.stdout[-160:]} {done.stderr[-160:]}")
        if gpu_slot is not None and self.gpu_allocator is not None:
            self.gpu_allocator.bind_owner(
                gpu_slot["uuid"], gpu_slot["slot"], job_id, gpu_slot["token"],
                {"runner_pid": ack["runner_pid"], "runner_started": ack["runner_started"], "boot_id": ack.get("boot_id")},
                state="RUNNING",
            )
        with self.store.tx():
            self.store.assert_job_lease(job_id, owner, lease["epoch"])
            ex = self.get_job(job_id)["exec"]
            ex.update(runner_pid=ack["runner_pid"], runner_started=ack["runner_started"], boot_id=ack.get("boot_id"), started_at=clock.now_iso())
            self.store.conn.execute("UPDATE jobs SET status='RUNNING', exec_json=? WHERE job_id=? AND status='SUBMITTING'", (strict_json_dumps(ex), job_id))
            self.store.append(
                job["run_id"], "job.launched", owner,
                {"job_id": job_id, "runner_pid": ack["runner_pid"], "timeout_seconds": int(res["wall_seconds"])}, subject_id=job_id,
            )
        return self.get_job(job_id)

    def _read_json_file(self, path: Path) -> tuple[dict[str, Any] | None, str | None]:
        try:
            return strict_json_loads(path.read_bytes(), require_object=True), None
        except FileNotFoundError:
            return None, None
        except Exception as exc:
            return None, str(exc)

    def observe(self, job_id: str) -> dict[str, Any]:
        job = self.get_job(job_id)
        jdir = Path(job["exec"]["job_dir"])
        outcome, o_err = self._read_json_file(jdir / "outcome.json")
        if outcome is not None:
            return {"job_id": job_id, "db_status": job["status"], "state": "FINISHED", "outcome": outcome}
        if o_err:
            return {"job_id": job_id, "db_status": job["status"], "state": "UNKNOWN", "reason": o_err}
        runner, r_err = self._read_json_file(jdir / "runner.json")
        status_doc, _ = self._read_json_file(jdir / "status.json")
        pid = (runner or {}).get("runner_pid") or job["exec"].get("runner_pid")
        started = (runner or {}).get("runner_started") or job["exec"].get("runner_started")
        if not pid or not started:
            claim, claim_err = self._read_json_file(jdir / "launch.claim")
            if claim is not None and claim.get("mode") == "FENCED":
                return {"job_id": job_id, "db_status": job["status"], "state": "NOT_STARTED", "fenced": True}
            if r_err or claim_err or claim is not None or (jdir / "launch.claim").exists():
                return {"job_id": job_id, "db_status": job["status"], "state": "UNKNOWN", "reason": "launch_claimed_without_identity"}
            return {"job_id": job_id, "db_status": job["status"], "state": "NOT_STARTED"}
        if not procs.is_alive(int(pid), str(started)):
            outcome, _ = self._read_json_file(jdir / "outcome.json")
            if outcome is not None:
                return {"job_id": job_id, "db_status": job["status"], "state": "FINISHED", "outcome": outcome}
            return {"job_id": job_id, "db_status": job["status"], "state": "LOST", "runner_pid": int(pid), "runner_started": str(started), "status_doc": status_doc}
        return {"job_id": job_id, "db_status": job["status"], "state": "RUNNING", "runner_pid": int(pid), "runner_started": str(started), "status_doc": status_doc}

    def cancel(self, job_id: str, *, owner: str = "host", reason: str = "cancelled") -> dict[str, Any]:
        """Request cancel atomically without ever erasing started facts, original wall_seconds, or usage."""
        self._require_outside_tx("cancel")
        lease = self.store.claim_job_lease(job_id, owner)
        job = self.get_job(job_id)
        if job["status"] in TERMINAL_STATUSES:
            return job
        obs = self.observe(job_id)
        if obs["state"] == "FINISHED":
            return self.reconcile_job(job_id, owner=owner)
        jdir = Path(job["exec"]["job_dir"])
        if job["status"] == "CREATED" and try_fence_launch(jdir, reason):
            return self._commit_terminal(
                job_id=job_id, owner=owner, lease_epoch=lease["epoch"], terminal_status="CANCELLED", started=False,
                actual_usage=None, release_budget=True, output_blobs=[], verification_receipt=None,
                completion_extra={"reason": reason, "cancelled": True},
                exec_patch={"cancel_requested": True, "cancel_reason": reason},
            )
        with self.store.tx():
            self.store.assert_job_lease(job_id, owner, lease["epoch"])
            cur = self.get_job(job_id)
            if cur["status"] in TERMINAL_STATUSES:
                return cur
            ex = {**cur["exec"], "cancel_requested": True, "cancel_reason": reason}
            self.store.conn.execute("UPDATE jobs SET exec_json=? WHERE job_id=?", (strict_json_dumps(ex), job_id))
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "cancel.req").write_text(f"{reason}\n", encoding="utf-8")
        return self.get_job(job_id)

    def _compute_actual_usage(self, resources: Mapping[str, Any], outcome: Mapping[str, Any]) -> dict[str, float | int] | None:
        if outcome.get("started") is not True:
            return {}
        wall = outcome.get("wall_seconds_used")
        if wall is None or isinstance(wall, bool) or not isinstance(wall, (int, float)) or wall < 0:
            return None
        used: dict[str, float | int] = {"job_submissions": 1, "cpu_seconds": clean_amount(float(resources["cpu_threads"]) * float(wall))}
        if resources.get("gpu") is not None:
            used["gpu_jobs"] = 1
            used["gpu_minutes"] = clean_amount(float(wall) / 60.0)
        return used

    def _commit_terminal(
        self, *, job_id: str, owner: str, lease_epoch: int, terminal_status: str, started: bool,
        actual_usage: Mapping[str, float | int] | None, release_budget: bool,
        output_blobs: list[tuple[str, Any, str | None]], verification_receipt: Mapping[str, Any] | None,
        completion_extra: Mapping[str, Any], exec_patch: Mapping[str, Any] | None = None,
        fault_hooks: Mapping[str, Callable[..., Any]] | None = None,
    ) -> dict[str, Any]:
        hooks = dict(fault_hooks or {})
        job = self.get_job(job_id)
        if job["status"] in TERMINAL_STATUSES:
            return job
        res_ref = job["exec"].get("reservation_ref")
        verdict = verification_receipt.get("overall_scientific_verdict") if verification_receipt else None

        planned_outputs = [(name, ids.new_id("artifact"), prepared, obj_type) for name, prepared, obj_type in output_blobs]
        receipt_ref = ids.new_id("artifact") if verification_receipt is not None else None
        receipt_blob = self.artifacts.prepare_bytes(strict_json_dumps(dict(verification_receipt)).encode("utf-8")) if verification_receipt is not None else None
        comp_doc = {
            "schema": "gx.v2.completion/1", "job_id": job_id, "run_id": job["run_id"], "status": terminal_status,
            "started": started,
            "outputs": {name: {"artifact_ref": ref, "sha256": prep.sha256, "bytes": prep.bytes} for name, ref, prep, _ in planned_outputs},
            "actual_usage": dict(actual_usage) if actual_usage is not None else None,
            "verification_receipt_ref": receipt_ref, "scientific_verdict": verdict, **dict(completion_extra),
        }
        comp_ref = ids.new_id("artifact")
        comp_blob = self.artifacts.prepare_bytes(strict_json_dumps(comp_doc).encode("utf-8"))

        if "after_blob_install" in hooks:
            hooks["after_blob_install"](job_id, output_blobs)
        fail_settle = bool(hooks.get("fail_budget_settle") and hooks["fail_budget_settle"](job_id))

        with self.store.tx():
            self.store.assert_job_lease(job_id, owner, lease_epoch)
            current = self.get_job(job_id)
            if current["status"] in TERMINAL_STATUSES:
                return current
            for name, ref, prep, obj_type in planned_outputs:
                self.artifacts.register_prepared(
                    job["run_id"], prep, media_type="application/json" if name.endswith(".json") else "application/octet-stream",
                    object_type=obj_type, origin_ref=job_id, ref=ref,
                )
            if receipt_blob is not None and receipt_ref is not None:
                self.artifacts.register_prepared(
                    job["run_id"], receipt_blob, media_type="application/json",
                    object_type="gx.sci_verification_receipt/1", origin_ref=job_id, ref=receipt_ref,
                )
            self.artifacts.register_prepared(
                job["run_id"], comp_blob, media_type="application/json", object_type="gx.v2.completion/1", origin_ref=job_id, ref=comp_ref
            )
            ex = {**current["exec"], **dict(exec_patch or {}), "started": started, "scientific_verdict": verdict, "verification_receipt_ref": receipt_ref}
            self.store.conn.execute(
                "UPDATE jobs SET status=?, completion_ref=?, exec_json=? WHERE job_id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                (terminal_status, comp_ref, strict_json_dumps(ex), job_id),
            )
            if res_ref:
                if release_budget and not started:
                    self.budgets.release(res_ref)
                elif fail_settle and actual_usage is not None:
                    self.budgets.mark_due(res_ref, actual_usage)
                else:
                    self.budgets.settle(res_ref, actual_usage)
            if receipt_ref is not None:
                self.store.append(
                    job["run_id"], "job.verified", owner,
                    {"job_id": job_id, "receipt_ref": receipt_ref, "overall_scientific_verdict": verdict}, subject_id=job_id,
                )
            term_eid = self.store.append(
                job["run_id"], "job.terminal", owner,
                {"job_id": job_id, "status": terminal_status, "completion_ref": comp_ref, "scientific_verdict": verdict},
                subject_id=job_id,
            )
            self.store.enqueue_outbox(f"job.terminal:{job_id}", term_eid)

        if "after_terminal_commit" in hooks:
            hooks["after_terminal_commit"](job_id)
        return self.get_job(job_id)

    def _mark_unknown(self, job_id: str, owner: str, lease_epoch: int, reason: str) -> dict[str, Any]:
        with self.store.tx():
            self.store.assert_job_lease(job_id, owner, lease_epoch)
            current = self.get_job(job_id)
            if current["status"] in TERMINAL_STATUSES:
                return current
            ex = {**current["exec"], "unknown_reason": reason}
            self.store.conn.execute(
                "UPDATE jobs SET status='OUTCOME_UNKNOWN', exec_json=? "
                "WHERE job_id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                (strict_json_dumps(ex), job_id),
            )
        return self.get_job(job_id)

    def reconcile_job(
        self, job_id: str, *, owner: str = "host", fault_hooks: Mapping[str, Callable[..., Any]] | None = None
    ) -> dict[str, Any]:
        self._require_outside_tx("reconcile_job")
        hooks = dict(fault_hooks or {})
        job = self.get_job(job_id)
        jdir = Path(job["exec"]["job_dir"])
        res_ref = job["exec"].get("reservation_ref")
        if res_ref:
            res = self.budgets.get_reservation(res_ref)
            if res["status"] == "DUE" and res["actual"] is not None:
                self.budgets.settle_due(res_ref)
        if job["status"] in TERMINAL_STATUSES:
            gslot = job["exec"].get("gpu_slot")
            if gslot and self.gpu_allocator and self.gpu_allocator.slot_for_job(job_id) is not None:
                proof = self.gpu_allocator.drain(gslot["uuid"], gslot["slot"], job_id, gslot["token"], terminate=False, cleanup_timeout_s=0.5)
                if proof["ready_to_release"]:
                    self.gpu_allocator.release(gslot["uuid"], gslot["slot"], job_id, gslot["token"], drain_proof=proof)
            return self.get_job(job_id)
        if job["status"] == "CREATED":
            if job["exec"].get("cancel_requested"):
                return self.cancel(job_id, owner=owner, reason=str(job["exec"].get("cancel_reason") or "cancelled"))
            if not (jdir / "launch.claim").exists():
                return job

        lease = self.store.claim_job_lease(job_id, owner)
        obs = self.observe(job_id)
        if obs["state"] == "RUNNING":
            with self.store.tx():
                self.store.assert_job_lease(job_id, owner, lease["epoch"])
                cur = self.get_job(job_id)
                if cur["status"] in TERMINAL_STATUSES:
                    return cur
                ex = {**cur["exec"], "runner_pid": obs["runner_pid"], "runner_started": obs["runner_started"]}
                if obs.get("status_doc"):
                    for k in ("tool_pid", "tool_started", "pgid"):
                        ex[k] = obs["status_doc"].get(k)
                self.store.conn.execute(
                    "UPDATE jobs SET status='RUNNING', exec_json=? WHERE job_id=? AND status IN ('SUBMITTING','RUNNING','OUTCOME_UNKNOWN')",
                    (strict_json_dumps(ex), job_id),
                )
            return self.get_job(job_id)

        if obs["state"] == "NOT_STARTED":
            # Atomic O_CREAT|O_EXCL fence: if launcher won the race, DO NOT release slot or fail!
            if not try_fence_launch(jdir, "fenced-unstarted"):
                return self.reconcile_job(job_id, owner=owner, fault_hooks=hooks)
            gslot = job["exec"].get("gpu_slot")
            if gslot and self.gpu_allocator and self.gpu_allocator.slot_for_job(job_id) is not None:
                proof = self.gpu_allocator.drain(gslot["uuid"], gslot["slot"], job_id, gslot["token"], never_started=True)
                if proof["ready_to_release"]:
                    self.gpu_allocator.release(gslot["uuid"], gslot["slot"], job_id, gslot["token"], drain_proof=proof)
            return self._commit_terminal(
                job_id=job_id, owner=owner, lease_epoch=lease["epoch"],
                terminal_status="CANCELLED" if job["exec"].get("cancel_requested") else "FAILED",
                started=False, actual_usage=None, release_budget=True, output_blobs=[], verification_receipt=None,
                completion_extra={"reason": "not_started_before_crash"}, fault_hooks=hooks,
            )

        if obs["state"] in ("LOST", "UNKNOWN"):
            return self._mark_unknown(job_id, owner, lease["epoch"], obs.get("reason") or obs["state"])

        outcome = obs["outcome"]
        cleanup = outcome.get("cleanup") or {}
        cleanup_failed_at_exit = cleanup.get("proven_gone") is not True or bool(cleanup.get("survivors")) or bool(cleanup.get("zombies"))
        if cleanup_failed_at_exit:
            pgid = outcome.get("pgid")
            now_empty = False
            if isinstance(pgid, int) and pgid > 0:
                try:
                    sample = resource_guard.group_sample(pgid)
                    now_empty = not sample["members"] and not sample["zombies"]
                except Exception:
                    now_empty = False
            if not now_empty:
                return self._mark_unknown(job_id, owner, lease["epoch"], "unproven_process_group_cleanup")

        # Include ALL observed & reaped descendant PIDs when proving GPU context absence!
        all_pids: set[int] = set()
        for p in list(outcome.get("observed_pids") or ()) + list(cleanup.get("reaped") or ()):
            if isinstance(p, int) and p > 0:
                all_pids.add(p)
        gslot = job["exec"].get("gpu_slot")
        drain_proof: dict[str, Any] | None = None
        if gslot and self.gpu_allocator and self.gpu_allocator.slot_for_job(job_id) is not None:
            drain_proof = self.gpu_allocator.drain(
                gslot["uuid"], gslot["slot"], job_id, gslot["token"],
                terminate=False, cleanup_timeout_s=0.5, never_started=(outcome.get("started") is False),
                owner_patch={
                    "tool_pid": outcome.get("tool_pid"), "tool_started": outcome.get("tool_started"),
                    "pgid": outcome.get("pgid"), "runner_pid": outcome.get("runner_pid"),
                    "runner_started": outcome.get("runner_started"), "pids": sorted(all_pids),
                },
            )
            if not drain_proof["ready_to_release"]:
                return self._mark_unknown(job_id, owner, lease["epoch"], "gpu_context_not_yet_clear")

        admission = self.artifacts.read_json(job["admission_ref"], run_id=job["run_id"])
        started = bool(outcome.get("started"))
        actual_usage = self._compute_actual_usage(job["resources"], outcome)
        inv = outcome.get("staged_inventory") or {}
        output_blobs: list[tuple[str, Any, str | None]] = []
        verified_blob_files: dict[str, tuple[Path, str]] = {}
        integrity_error: str | None = None
        if started and not cleanup_failed_at_exit:
            try:
                staged_files = self.artifacts.verify_staged_outputs(jdir / "out", inv)
                expected_outs = set(admission.get("expected_outputs") or ())
                if expected_outs and not expected_outs.issubset(staged_files.keys()):
                    integrity_error = f"missing_expected_outputs:{sorted(expected_outs - set(staged_files))}"
                else:
                    out_types = admission.get("output_types") or {}
                    # Install immutable blobs FIRST and re-verify installed blob digest against runner inventory (zero TOCTOU!).
                    for name, (fpath, exp_sha) in sorted(staged_files.items()):
                        prep = self.artifacts.prepare_file(fpath)
                        exp_bytes = int(inv[name]["bytes"])
                        if prep.sha256 != exp_sha or prep.bytes != exp_bytes:
                            raise ArtifactHashMismatch(f"output {name!r} mutated during install")
                        output_blobs.append((name, prep, out_types.get(name)))
                        verified_blob_files[name] = (prep.blob_path, prep.sha256)
            except ArtifactHashMismatch as exc:
                integrity_error = str(exc)
                output_blobs = []
                verified_blob_files = {}

        had_rogue = bool(cleanup.get("had_descendants")) and outcome.get("exit_code") == 0
        if not started and outcome.get("cancelled"):
            terminal_status = "CANCELLED"
        elif cleanup_failed_at_exit or integrity_error is not None or had_rogue:
            terminal_status = "FAILED"
        elif outcome.get("cancelled"):
            terminal_status = "CANCELLED"
        elif outcome.get("timed_out") or outcome.get("guard_abort") or outcome.get("exit_code") != 0:
            terminal_status = "FAILED"
        else:
            terminal_status = "SUCCEEDED"

        verification_receipt: dict[str, Any] | None = None
        if terminal_status == "SUCCEEDED":
            # Verifier reads ONLY the exact immutable installed blobs (NEVER mutable staging dir!).
            verification_receipt = assess(
                admission, verified_blob_files, ReadOnlyVerifierContext(self.artifacts, job["run_id"]), registry=self.verifier_registry
            )

        settled = self._commit_terminal(
            job_id=job_id, owner=owner, lease_epoch=lease["epoch"], terminal_status=terminal_status,
            started=started, actual_usage=actual_usage, release_budget=(not started),
            output_blobs=output_blobs if terminal_status == "SUCCEEDED" else [],
            verification_receipt=verification_receipt,
            completion_extra={
                "exit_code": outcome.get("exit_code"), "timed_out": outcome.get("timed_out"),
                "cancelled": outcome.get("cancelled"), "guard_abort": outcome.get("guard_abort"),
                "cleanup": cleanup, "cleanup_failed_at_exit": cleanup_failed_at_exit,
                "integrity_error": integrity_error, "had_rogue_descendants": had_rogue,
            },
            fault_hooks=hooks,
        )
        if gslot and drain_proof and drain_proof["ready_to_release"] and self.gpu_allocator:
            if self.gpu_allocator.slot_for_job(job_id) is not None:
                self.gpu_allocator.release(gslot["uuid"], gslot["slot"], job_id, gslot["token"], drain_proof=drain_proof)
        shutil.rmtree(jdir / "out", ignore_errors=True)
        return settled

    def wait(self, job_id: str, *, timeout_seconds: float = 60.0, poll_interval: float = 0.05, owner: str = "host") -> dict[str, Any]:
        deadline = time.monotonic() + timeout_seconds
        while True:
            job = self.reconcile_job(job_id, owner=owner)
            if job["status"] in TERMINAL_STATUSES or time.monotonic() >= deadline:
                return job
            time.sleep(poll_interval)

    def reconcile(self, run_id: str, *, owner: str = "host", fault_hooks: Mapping[str, Callable[..., Any]] | None = None) -> list[dict[str, Any]]:
        rows = self.store.conn.execute("SELECT job_id FROM jobs WHERE run_id=? ORDER BY rowid ASC", (run_id,)).fetchall()
        return [self.reconcile_job(r["job_id"], owner=owner, fault_hooks=fault_hooks) for r in rows]


__all__ = ["BoundCall", "ComputeEngine", "TERMINAL_STATUSES"]
