"""Node-shared SQLite GPU slot allocator with lock-free probing and dual-proof release."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import time
from typing import Any, Callable, Mapping, Sequence

from ..capabilities import procs
from ..errors import OutcomeUnknown, ResourceDenied, SchemaInvalid, StaleRevision
from ..jobs import resource_guard
from .store import Store, strict_json_dumps, strict_json_loads

_GPU_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=FULL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA recursive_triggers=ON;",
    "PRAGMA busy_timeout=15000;",
)
_GPU_DDL = (
    "CREATE TABLE gpu_slots(uuid TEXT,slot INTEGER,job_id TEXT NOT NULL,token TEXT NOT NULL,\n"
    " mib INTEGER NOT NULL,state TEXT NOT NULL,owner_json TEXT NOT NULL,PRIMARY KEY(uuid,slot)) STRICT;\n"
)
_GPU_IDX_DDL = "CREATE INDEX IF NOT EXISTS idx_gpu_slots_job ON gpu_slots(job_id);"


def try_fence_launch(job_dir: Path, reason: str) -> bool:
    """Atomically fence launch via single kernel O_CREAT|O_EXCL `launch.claim` file.

    Returns True iff this call fenced (or found an existing FENCED record), proving launcher
    never ran and can never run. Returns False iff launcher already claimed `launch.claim`.
    """
    job_dir.mkdir(parents=True, exist_ok=True)
    claim = job_dir / "launch.claim"
    payload = json.dumps({"mode": "FENCED", "reason": reason}, sort_keys=True).encode("utf-8") + b"\n"
    try:
        fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            doc = json.loads(claim.read_text(encoding="utf-8"))
            return isinstance(doc, dict) and doc.get("mode") == "FENCED"
        except (OSError, ValueError):
            return False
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
    return True


def current_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown-boot"


def _parse_gpu_csv(text: str) -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    for raw in text.splitlines():
        if not (line := raw.strip()):
            continue
        cells = [c.strip() for c in line.split(",")]
        if len(cells) < 6:
            raise ResourceDenied(f"unparseable nvidia-smi row: {line!r}")
        idx, uuid, name = int(cells[0]), cells[1], cells[2]
        used, free, total = int(cells[3]), int(cells[4]), int(cells[5])
        if not uuid.startswith("GPU-") or total <= 0 or used < 0 or free < 0 or used > total:
            raise ResourceDenied(f"invalid nvidia-smi metrics: {line!r}")
        devices.append({
            "index": idx, "uuid": uuid, "name": name, "memory_used_mib": used,
            "memory_free_mib": free, "memory_total_mib": total,
            "driver_version": cells[6] if len(cells) > 6 else "",
        })
    return devices


def default_device_probe(*, timeout: float = 5.0) -> dict[str, Any]:
    binary = shutil.which("nvidia-smi")
    if not binary:
        return {"ok": False, "reason": "nvidia_smi_missing", "devices": []}
    res = procs.run_bounded(
        [binary, "--query-gpu=index,uuid,name,memory.used,memory.free,memory.total,driver_version", "--format=csv,noheader,nounits"],
        timeout=timeout,
    )
    if not res.get("ran") or res.get("exit_code") != 0:
        return {"ok": False, "reason": res.get("reason") or f"exit_{res.get('exit_code')}", "devices": []}
    try:
        return {"ok": True, "devices": _parse_gpu_csv(res.get("stdout", ""))}
    except Exception as exc:
        return {"ok": False, "reason": str(exc), "devices": []}


def default_compute_apps_probe(*, timeout: float = 5.0) -> dict[str, Any]:
    binary = shutil.which("nvidia-smi")
    if not binary:
        return {"ok": False, "reason": "nvidia_smi_missing", "apps": []}
    res = procs.run_bounded(
        [binary, "--query-compute-apps=gpu_uuid,pid,used_memory", "--format=csv,noheader,nounits"],
        timeout=timeout,
    )
    if not res.get("ran") or res.get("exit_code") != 0:
        return {"ok": False, "reason": res.get("reason") or f"exit_{res.get('exit_code')}", "apps": []}
    apps: list[dict[str, Any]] = []
    for raw in res.get("stdout", "").splitlines():
        if not (line := raw.strip()):
            continue
        cells = [c.strip() for c in line.split(",")]
        if len(cells) < 2 or not cells[1].isdigit():
            return {"ok": False, "reason": f"unparseable compute-apps row: {line!r}", "apps": []}
        mem = int(cells[2]) if len(cells) > 2 and cells[2].isdigit() else None
        apps.append({"uuid": cells[0], "pid": int(cells[1]), "used_mib": mem})
    return {"ok": True, "apps": apps}


class GpuAllocator:
    """Node-level GPU slot manager owning a dedicated SQLite WAL database."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        device_probe: Callable[[float], dict[str, Any]] | None = None,
        compute_apps_probe: Callable[[float], dict[str, Any]] | None = None,
        group_probe: Callable[[int], dict[str, Any]] | None = None,
        pid_start_fn: Callable[[int], str | None] | None = None,
        signal_pg_fn: Callable[[int, int], None] | None = None,
        boot_id_fn: Callable[[], str] = current_boot_id,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        for pragma in _GPU_PRAGMAS:
            self.conn.execute(pragma)
        tbl = self.conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='gpu_slots'").fetchone()
        if tbl is None:
            with self._tx():
                self.conn.execute(_GPU_DDL)
                self.conn.execute(_GPU_IDX_DDL)
        elif "job_id TEXT NOT NULL UNIQUE" in str(tbl["sql"] or ""):
            with self._tx():
                self.conn.execute("ALTER TABLE gpu_slots RENAME TO _gpu_slots_legacy")
                self.conn.execute(_GPU_DDL)
                self.conn.execute(
                    "INSERT INTO gpu_slots(uuid,slot,job_id,token,mib,state,owner_json) "
                    "SELECT uuid,slot,job_id,token,mib,state,owner_json FROM _gpu_slots_legacy"
                )
                self.conn.execute("DROP TABLE _gpu_slots_legacy")
                self.conn.execute(_GPU_IDX_DDL)
        else:
            with self._tx():
                self.conn.execute(_GPU_IDX_DDL)
        self._device_probe = device_probe or (lambda t: default_device_probe(timeout=t))
        self._apps_probe = compute_apps_probe or (lambda t: default_compute_apps_probe(timeout=t))
        self._group_probe = group_probe or (lambda pgid: resource_guard.group_sample(pgid))
        self._pid_start = pid_start_fn or (lambda pid: procs.process_start_ticks(pid, raise_unreadable=True))
        self._signal_pg = signal_pg_fn or os.killpg
        self._boot_id = boot_id_fn
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def _tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        else:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    def _row_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "uuid": r["uuid"], "slot": int(r["slot"]), "job_id": r["job_id"], "token": r["token"],
            "mib": int(r["mib"]), "state": r["state"], "owner": strict_json_loads(r["owner_json"], require_object=True),
        }

    def list_slots(self, uuid: str | None = None) -> list[dict[str, Any]]:
        rows = (
            self.conn.execute("SELECT * FROM gpu_slots WHERE uuid=? ORDER BY slot", (uuid,)).fetchall()
            if uuid is not None
            else self.conn.execute("SELECT * FROM gpu_slots ORDER BY uuid, slot").fetchall()
        )
        return [self._row_dict(r) for r in rows]

    def slots_for_job(self, job_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM gpu_slots WHERE job_id=? ORDER BY uuid, slot", (job_id,)).fetchall()
        return [self._row_dict(r) for r in rows]

    def slot_for_job(self, job_id: str) -> dict[str, Any] | None:
        slots = self.slots_for_job(job_id)
        return slots[0] if slots else None

    def _probe_devices_with_retry(self, *, attempts: int, timeout_s: float, backoff_s: float) -> tuple[list[dict[str, Any]], float]:
        last_reason = "unknown"
        for i in range(max(1, attempts)):
            reading = self._device_probe(timeout_s)
            sampled_at = self._monotonic()
            if reading.get("ok") is True and reading.get("devices"):
                return list(reading["devices"]), sampled_at
            last_reason = str(reading.get("reason") or "empty_device_list")
            if i + 1 < attempts:
                self._sleep(backoff_s * (i + 1))
        raise ResourceDenied(f"GPU probe unavailable after {attempts} attempt(s): {last_reason}", details={"rule": "gpu_probe_unavailable", "reason": last_reason})

    def _reclaim_service_slots(self, uuids: Sequence[str], *, exclude_job_id: str, max_gpus: int | None = None, wait_s: float = 2.0) -> bool:
        """Preempt reclaimable `service_lease` holders on target GPUs (bounded to `max_gpus`) so compute jobs can run."""
        reclaimed_any = False
        targets: list[tuple[str, list[dict[str, Any]]]] = []
        seen_jobs: set[str] = set()
        reclaimed_uuids: set[str] = set()
        for u in uuids:
            if max_gpus is not None and len(reclaimed_uuids) >= max_gpus:
                break
            found_on_u = False
            for h in self.list_slots(u):
                jid = str(h["job_id"])
                own = h.get("owner") or {}
                if jid != exclude_job_id and jid not in seen_jobs and own.get("kind") == "service_lease" and own.get("reclaimable") is True:
                    seen_jobs.add(jid)
                    found_on_u = True
                    cur_slots = self.slots_for_job(jid)
                    if not cur_slots:
                        reclaimed_any = True
                        continue
                    targets.append((jid, cur_slots))
            if found_on_u:
                reclaimed_uuids.add(u)
            else:
                # Previously observed reclaimable service on `u` already exited/released before helper ran -> retry acquire!
                reclaimed_any = True
        if not targets:
            return reclaimed_any
        for jid, entries in targets:
            if not entries:
                reclaimed_any = True
                continue
            own = entries[0].get("owner") or {}
            pid = own.get("pid")
            pgid = own.get("pgid")
            pstart = own.get("pid_start")
            alive = False
            if isinstance(pid, int) and pstart:
                try:
                    alive = (self._pid_start(pid) == str(pstart))
                except Exception:
                    alive = False
            if alive:
                try:
                    if isinstance(pgid, int) and pgid > 0:
                        self._signal_pg(pgid, signal.SIGTERM)
                    else:
                        os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = self._monotonic() + max(0.2, float(wait_s))
                while self._monotonic() < deadline:
                    if not self.slots_for_job(jid):
                        reclaimed_any = True
                        break
                    try:
                        if self._pid_start(pid) != str(pstart):
                            break
                    except Exception:
                        break
                    self._sleep(0.05)
            rem = self.slots_for_job(jid)
            if not rem:
                reclaimed_any = True
            elif self.release_job_slots(jid, rem, terminate=False, never_started=False):
                reclaimed_any = True
        return reclaimed_any

    def acquire(
        self, job_id: str, need_mib: int, *, max_slots: int = 3, min_free_mib: int = 8192,
        exclusive: bool = False, expected_uuid: str | None = None, exclude_uuids: Any = None,
        owner_meta: Mapping[str, Any] | None = None, count: int = 1, max_probe_age_s: float = 5.0,
        probe_attempts: int = 3, probe_timeout_s: float = 5.0, probe_backoff_s: float = 0.05, max_acquire_rounds: int = 3,
    ) -> dict[str, Any]:
        """Lock-free GPU probe + atomic single- or multi-GPU gang reservation before fork."""
        if isinstance(need_mib, bool) or not isinstance(need_mib, int) or need_mib <= 0 or max_slots < 1:
            raise SchemaInvalid(f"invalid acquire parameters need_mib={need_mib!r} max_slots={max_slots!r}")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise SchemaInvalid(f"invalid GPU count={count!r}")
        excl_set = {str(u).strip() for u in (exclude_uuids or ()) if str(u).strip()}
        for _ in range(max(1, max_acquire_rounds)):
            devices, sampled_at = self._probe_devices_with_retry(attempts=probe_attempts, timeout_s=probe_timeout_s, backoff_s=probe_backoff_s)
            if expected_uuid is not None:
                want_uuids = [u.strip() for u in str(expected_uuid).split(",") if u.strip()]
                if len(set(want_uuids)) != len(want_uuids):
                    raise SchemaInvalid(f"duplicate GPU UUID in expected_uuid={expected_uuid!r}")
                by_u = {d["uuid"]: d for d in devices}
                missing_u = [u for u in want_uuids if u not in by_u]
                if missing_u or len(want_uuids) < count:
                    raise ResourceDenied(f"expected GPU UUID {expected_uuid} not found", details={"rule": "gpu_uuid_mismatch"})
                candidates = [by_u[u] for u in want_uuids]
            else:
                candidates = sorted(devices, key=lambda d: d["memory_free_mib"], reverse=True)
            with self._tx():
                if self._monotonic() - sampled_at > max_probe_age_s:
                    continue
                if self.slots_for_job(job_id):
                    raise ResourceDenied(f"job {job_id} already owns a GPU slot", details={"rule": "duplicate_gpu_slot"})
                picked: list[tuple[dict[str, Any], int, bool, int]] = []
                picked_uuids: set[str] = set()
                reclaimable_uuids: list[str] = []
                last_err: ResourceDenied | None = None
                is_service_req = bool((owner_meta or {}).get("kind") == "service_lease")
                for dev in candidates:
                    uuid = dev["uuid"]
                    if uuid in picked_uuids or (expected_uuid is None and uuid in excl_set):
                        continue
                    holders = self.list_slots(uuid)
                    has_reclaimable = (not is_service_req) and any(
                        h["owner"].get("kind") == "service_lease" and h["owner"].get("reclaimable") is True and h["job_id"] != job_id
                        for h in holders
                    )
                    used_slots = {h["slot"] for h in holders}
                    is_excl = bool(exclusive) or (count > 1) or (need_mib > int(dev["memory_total_mib"]) // 2)
                    if holders and (is_excl or any(h["owner"].get("exclusive") for h in holders)):
                        if has_reclaimable:
                            reclaimable_uuids.append(uuid)
                        last_err = ResourceDenied(f"GPU {uuid} exclusive conflict", details={"rule": "gpu_exclusive_conflict"})
                        continue
                    if len(holders) >= max_slots:
                        if has_reclaimable:
                            reclaimable_uuids.append(uuid)
                        last_err = ResourceDenied(f"GPU {uuid} full ({len(holders)}/{max_slots})", details={"rule": "gpu_slots_full"})
                        continue
                    if sum(h["mib"] for h in holders) + need_mib + min_free_mib > int(dev["memory_total_mib"]):
                        if has_reclaimable:
                            reclaimable_uuids.append(uuid)
                        last_err = ResourceDenied(f"GPU {uuid} declared VRAM exceeds total", details={"rule": "gpu_declared_vram_exceeded"})
                        continue
                    eff_free = int(dev["memory_free_mib"]) - sum(h["mib"] for h in holders if h["state"] == "RESERVED")
                    if need_mib + min_free_mib > eff_free:
                        if has_reclaimable:
                            reclaimable_uuids.append(uuid)
                        last_err = ResourceDenied(f"GPU {uuid} free {eff_free} MiB insufficient", details={"rule": "gpu_free_vram_insufficient"})
                        continue
                    slot = next(s for s in range(max_slots) if s not in used_slots)
                    picked.append((dev, slot, is_excl, eff_free))
                    picked_uuids.add(uuid)
                    if len(picked) == count:
                        break
                if len(picked) == count:
                    token = secrets.token_hex(16)
                    entries: list[dict[str, Any]] = []
                    for dev, slot, is_excl, eff_free in picked:
                        uuid = dev["uuid"]
                        owner = {
                            **dict(owner_meta or {}), "boot_id": self._boot_id(), "exclusive": is_excl,
                            "device_name": dev["name"], "device_total_mib": int(dev["memory_total_mib"]),
                            "gpu_count": count,
                        }
                        self.conn.execute(
                            "INSERT INTO gpu_slots(uuid, slot, job_id, token, mib, state, owner_json) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?)",
                            (uuid, slot, job_id, token, need_mib, strict_json_dumps(owner)),
                        )
                        entries.append({
                            "uuid": uuid, "slot": slot, "job_id": job_id, "token": token, "mib": need_mib,
                            "state": "RESERVED", "device": dev, "owner": owner, "headroom_mib": eff_free - need_mib,
                        })
                    return {**entries[0], "uuids": [e["uuid"] for e in entries], "slots": entries}
                if count > len(devices):
                    raise ResourceDenied(
                        f"requested {count} GPUs but node only has {len(devices)}",
                        details={"rule": "gpu_count_exceeds_node", "needed_gpus": count, "node_gpus": len(devices)},
                    )
                if not reclaimable_uuids:
                    if last_err is not None:
                        raise last_err
                    raise ResourceDenied(
                        f"need {count} eligible GPUs, only {len(picked)} available",
                        details={"rule": "gpu_slots_full", "needed_gpus": count, "available_gpus": len(picked)},
                    )
            if self._reclaim_service_slots(reclaimable_uuids, exclude_job_id=job_id, max_gpus=max(1, count - len(picked))):
                continue
            if last_err is not None:
                raise last_err
            raise ResourceDenied(
                f"need {count} eligible GPUs, only {len(picked)} available",
                details={"rule": "gpu_slots_full", "needed_gpus": count, "available_gpus": len(picked)},
            )
        raise ResourceDenied("GPU probe remained stale across retries", details={"rule": "gpu_probe_stale"})

    def verify_slot_limits(
        self, uuid: str, slot: int, job_id: str, token: str, *, max_slots: int, min_free_mib: int,
        device: Mapping[str, Any], headroom_mib: int | None = None,
    ) -> None:
        """Re-check an already-acquired RESERVED slot against tightened live slot/free-VRAM ceilings."""
        with self._tx():
            holders = self.list_slots(uuid)
            mine = next((h for h in holders if h["slot"] == slot and h["job_id"] == job_id and h["token"] == token), None)
            if mine is None or mine["state"] != "RESERVED":
                raise StaleRevision(f"GPU slot for {job_id} is no longer RESERVED")
            if max_slots < 1 or len(holders) > max_slots:
                raise ResourceDenied(f"GPU {uuid} exceeds live slot limit ({len(holders)}/{max_slots})", details={"rule": "gpu_slots_full"})
            if sum(h["mib"] for h in holders) + min_free_mib > int(device["memory_total_mib"]):
                raise ResourceDenied(f"GPU {uuid} declared VRAM exceeds total under live min_free_mib", details={"rule": "gpu_declared_vram_exceeded"})
            rem_free = int(device["memory_free_mib"]) - sum(h["mib"] for h in holders if h["state"] == "RESERVED")
            if rem_free < min_free_mib or (headroom_mib is not None and headroom_mib < min_free_mib):
                raise ResourceDenied(f"GPU {uuid} remaining free VRAM below live min_free_mib ({min_free_mib})", details={"rule": "gpu_free_vram_insufficient"})

    def bind_owner(
        self, uuid: str, slot: int, job_id: str, token: str, owner_patch: Mapping[str, Any], *, state: str | None = None
    ) -> dict[str, Any]:
        with self._tx():
            row = self.conn.execute(
                "SELECT state, owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (uuid, slot, job_id, token),
            ).fetchone()
            if row is None:
                raise StaleRevision(f"stale or unknown GPU slot token for {job_id}")
            if row["state"] in ("DRAINING", "HELD_UNKNOWN"):
                raise StaleRevision(f"GPU slot for {job_id} is {row['state']}; launch blocked")
            owner = strict_json_loads(row["owner_json"], require_object=True)
            owner.update(dict(owner_patch))
            new_state = state or row["state"]
            self.conn.execute(
                "UPDATE gpu_slots SET state=?, owner_json=? WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (new_state, strict_json_dumps(owner), uuid, slot, job_id, token),
            )
            return {"uuid": uuid, "slot": slot, "job_id": job_id, "token": token, "state": new_state, "owner": owner}

    def bind_job_slots(
        self, job_id: str, slots: list[Mapping[str, Any]], owner_patch: Mapping[str, Any], *, state: str | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically update owner metadata & state across ALL GPU slots belonging to a multi-GPU job/seat."""
        updated: list[dict[str, Any]] = []
        with self._tx():
            for sl in slots:
                uuid, slot, token = str(sl["uuid"]), int(sl["slot"]), str(sl["token"])
                row = self.conn.execute(
                    "SELECT state, owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                    (uuid, slot, job_id, token),
                ).fetchone()
                if row is None:
                    raise StaleRevision(f"stale or unknown GPU slot token for {job_id}")
                if row["state"] in ("DRAINING", "HELD_UNKNOWN"):
                    raise StaleRevision(f"GPU slot for {job_id} is {row['state']}; launch blocked")
                owner = strict_json_loads(row["owner_json"], require_object=True)
                owner.update(dict(owner_patch))
                new_state = state or row["state"]
                self.conn.execute(
                    "UPDATE gpu_slots SET state=?, owner_json=? WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                    (new_state, strict_json_dumps(owner), uuid, slot, job_id, token),
                )
                updated.append({"uuid": uuid, "slot": slot, "job_id": job_id, "token": token, "state": new_state, "owner": owner})
        return updated

    def commit_drained_slots(self, job_id: str, drain_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> bool:
        """Single-transaction exact-set atomic DELETE for all drained slots of a job/seat (zero partial release!)."""
        if not drain_pairs:
            return not self.slots_for_job(job_id)
        if not all(
            p.get("proven_gone") is True and p.get("context_clear") is True and p.get("ready_to_release") is True
            and isinstance(p.get("proof_token"), str) and p["proof_token"]
            and p.get("uuid") == sl["uuid"] and p.get("slot") == sl["slot"] and p.get("job_id") == job_id
            for sl, p in drain_pairs
        ):
            return False
        want_keys = {(str(sl["uuid"]), int(sl["slot"])) for sl, _p in drain_pairs}
        with self._tx():
            live_rows = self.slots_for_job(job_id)
            if not live_rows:
                return True
            if {(s["uuid"], s["slot"]) for s in live_rows} != want_keys:
                return False
            for sl, p in drain_pairs:
                uuid_s, slot_i, tok_s = str(sl["uuid"]), int(sl["slot"]), str(sl["token"])
                row = self.conn.execute(
                    "SELECT state, owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                    (uuid_s, slot_i, job_id, tok_s),
                ).fetchone()
                if row is None or row["state"] != "DRAINING":
                    return False
                owner = strict_json_loads(row["owner_json"], require_object=True)
                if owner.get("last_drain_token") != p["proof_token"]:
                    return False
            for sl, _p in drain_pairs:
                self.conn.execute(
                    "DELETE FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                    (str(sl["uuid"]), int(sl["slot"]), job_id, str(sl["token"])),
                )
        return True

    def release_job_slots(
        self, job_id: str, slots: list[Mapping[str, Any]] | None = None, *,
        never_started: bool = False, terminate: bool = False, owner_patch: Mapping[str, Any] | None = None,
    ) -> bool:
        """Single-transaction exact-set group-atomic drain & release for all slots of a job/seat."""
        live_all = self.slots_for_job(job_id)
        if not live_all:
            return True
        targets = list(slots) if slots is not None else live_all
        if {(str(sl["uuid"]), int(sl["slot"])) for sl in targets} != {(s["uuid"], s["slot"]) for s in live_all}:
            return False
        proofs = [
            (
                sl,
                self.drain(
                    str(sl["uuid"]), int(sl["slot"]), job_id, str(sl["token"]),
                    terminate=terminate, cleanup_timeout_s=0.5, never_started=never_started, owner_patch=owner_patch,
                ),
            )
            for sl in targets
        ]
        return self.commit_drained_slots(job_id, proofs)

    def _check_context_clear(self, uuid: str, job_id: str, owner: Mapping[str, Any], timeout_s: float) -> tuple[bool, str]:
        reading = self._apps_probe(timeout_s)
        if reading.get("ok") is not True:
            return False, f"compute_apps_probe_unreadable:{reading.get('reason')}"
        tracked = {owner[k] for k in ("tool_pid", "runner_pid", "pgid") if isinstance(owner.get(k), int) and owner[k] > 0}
        tracked.update(p for p in (owner.get("pids") or ()) if isinstance(p, int) and p > 0)
        for app in reading.get("apps") or ():
            if app.get("uuid") != uuid:
                continue
            if app.get("job_id") == job_id:
                return False, "device_context_still_active_for_job"
            if isinstance(app.get("pid"), int) and app["pid"] in tracked:
                return False, f"device_context_still_active_pid_{app['pid']}"
        return True, "context_clear"

    def _verified_pgid_leader(self, owner: Mapping[str, Any], pgid: int) -> tuple[int, str] | None:
        """Only return (pid, start_ticks) when that exact PID IS the pgid leader (never cross-verify!)."""
        for pid_k, ticks_k in (("tool_pid", "tool_started"), ("runner_pid", "runner_started")):
            pid, ticks = owner.get(pid_k), owner.get(ticks_k)
            if isinstance(pid, int) and pid == pgid and ticks:
                return pid, str(ticks)
        return None

    def drain(
        self, uuid: str, slot: int, job_id: str, token: str, *, terminate: bool = True,
        grace_s: float = 1.0, cleanup_timeout_s: float = 2.0, probe_timeout_s: float = 5.0,
        never_started: bool = False, owner_patch: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fence late launches, verify process group (incl. zombies) empty AND GPU context absent."""
        with self._tx():
            row = self.conn.execute(
                "SELECT owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (uuid, slot, job_id, token),
            ).fetchone()
            if row is None:
                raise StaleRevision(f"stale GPU slot token for {job_id}")
            owner = strict_json_loads(row["owner_json"], require_object=True)
            if owner_patch:
                existing_pids = set(p for p in (owner.get("pids") or ()) if isinstance(p, int) and p > 0)
                new_pids = set(p for p in (owner_patch.get("pids") or ()) if isinstance(p, int) and p > 0)
                owner.update(dict(owner_patch))
                if existing_pids or new_pids:
                    owner["pids"] = sorted(existing_pids | new_pids)
            if never_started and not (owner.get("kind") == "seat_lease" and owner.get("launching")):
                owner["never_started"] = True
            # Increment drain_epoch and clear any older proof so out-of-order probes can NEVER clobber newer state.
            drain_epoch = int(owner.get("drain_epoch") or 0) + 1
            owner["drain_epoch"] = drain_epoch
            owner["last_drain_token"] = None
            self.conn.execute(
                "UPDATE gpu_slots SET state='DRAINING', owner_json=? WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (strict_json_dumps(owner), uuid, slot, job_id, token),
            )

        proven_gone, gone_reason = False, "unproven"
        if owner.get("never_started") is True:
            proven_gone, gone_reason = True, "never_started"
        elif owner.get("boot_id") and owner["boot_id"] != self._boot_id():
            proven_gone, gone_reason = True, "host_rebooted"
        else:
            pgid = owner.get("pgid")
            if not isinstance(pgid, int) or pgid <= 0:
                gone_reason = "missing_pgid_identity"
            else:
                try:
                    leader = self._verified_pgid_leader(owner, pgid)
                    if terminate and leader is not None and self._pid_start(leader[0]) == leader[1]:
                        try:
                            self._signal_pg(pgid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        end_grace = self._monotonic() + grace_s
                        while self._monotonic() < end_grace and self._group_probe(pgid).get("members"):
                            self._sleep(0.05)
                        if self._pid_start(leader[0]) == leader[1]:
                            try:
                                self._signal_pg(pgid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    deadline = self._monotonic() + cleanup_timeout_s
                    while True:
                        sample = self._group_probe(pgid)
                        members, zombies = sample.get("members") or [], sample.get("zombies") or []
                        if not members and not zombies:
                            proven_gone, gone_reason = True, "group_empty"
                            break
                        if self._monotonic() >= deadline:
                            gone_reason = "zombies_remaining" if (zombies and not members) else "survivors_remaining"
                            break
                        self._sleep(0.05)
                except Exception as exc:
                    gone_reason = f"group_probe_error:{type(exc).__name__}"

        context_clear, ctx_reason = self._check_context_clear(uuid, job_id, owner, probe_timeout_s)
        ready = bool(proven_gone and context_clear)
        proof_token = secrets.token_hex(12) if ready else None
        proof = {
            "uuid": uuid, "slot": slot, "job_id": job_id, "drain_epoch": drain_epoch, "proof_token": proof_token,
            "proven_gone": proven_gone, "gone_reason": gone_reason,
            "context_clear": context_clear, "context_reason": ctx_reason, "ready_to_release": ready,
        }
        with self._tx():
            row = self.conn.execute(
                "SELECT owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (uuid, slot, job_id, token),
            ).fetchone()
            if row is not None:
                cur_owner = strict_json_loads(row["owner_json"], require_object=True)
                if int(cur_owner.get("drain_epoch") or 0) != drain_epoch:
                    # A newer drain superseded this probe; refuse to overwrite newer decision!
                    return {
                        **proof, "proof_token": None, "ready_to_release": False,
                        "context_reason": "drain_superseded",
                    }
                cur_owner["last_drain"] = proof
                cur_owner["last_drain_token"] = proof_token
                self.conn.execute(
                    "UPDATE gpu_slots SET state=?, owner_json=? WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                    ("DRAINING" if ready else "HELD_UNKNOWN", strict_json_dumps(cur_owner), uuid, slot, job_id, token),
                )
        return proof

    def release(self, uuid: str, slot: int, job_id: str, token: str, *, drain_proof: Mapping[str, Any]) -> bool:
        """Token- & proof-nonce-gated release; rejects cross-job, obsolete, or unproven proofs."""
        if (
            drain_proof.get("proven_gone") is not True
            or drain_proof.get("context_clear") is not True
            or drain_proof.get("uuid") != uuid
            or drain_proof.get("slot") != slot
            or drain_proof.get("job_id") != job_id
            or not isinstance(drain_proof.get("proof_token"), str)
            or not drain_proof["proof_token"]
        ):
            raise OutcomeUnknown(f"refusing GPU release for {job_id}: unproven or mismatched drain_proof", details=dict(drain_proof))
        with self._tx():
            row = self.conn.execute(
                "SELECT state, owner_json FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?",
                (uuid, slot, job_id, token),
            ).fetchone()
            if row is None:
                raise StaleRevision(f"stale token or missing GPU slot on release for {job_id}")
            owner = strict_json_loads(row["owner_json"], require_object=True)
            if row["state"] != "DRAINING" or owner.get("last_drain_token") != drain_proof["proof_token"]:
                raise OutcomeUnknown(
                    f"refusing GPU release for {job_id}: drain_proof superseded (state={row['state']})",
                    details={"state": row["state"]},
                )
            self.conn.execute(
                "DELETE FROM gpu_slots WHERE uuid=? AND slot=? AND job_id=? AND token=?", (uuid, slot, job_id, token)
            )
        return True

    def reconcile(self, project_stores: Mapping[str, Store] | None = None) -> dict[str, Any]:
        """Bidirectional group-atomic audit across node `gpu_slots` and project DBs without releasing unproven slots."""
        stores = dict(project_stores or {})
        released, held_unknown, active, missing_slots = [], [], [], []
        by_job: dict[str, list[dict[str, Any]]] = {}
        for entry in self.list_slots():
            by_job.setdefault(entry["job_id"], []).append(entry)
        for job_id, entries in by_job.items():
            owner = entries[0]["owner"]
            # Reclaimable hot-weights service leases: verify live PID + start ticks, else release safely!
            if owner.get("kind") == "service_lease":
                s_pid, s_ticks = owner.get("pid"), owner.get("pid_start")
                if isinstance(s_pid, int) and s_ticks and self._pid_start(s_pid) == str(s_ticks):
                    active.append(job_id)
                    continue
                if self.release_job_slots(job_id, entries, terminate=False, never_started=False):
                    released.append(job_id)
                else:
                    held_unknown.append(job_id)
                continue
            # Seat leases (heterogeneous child branches): verify real child or creator liveness; release crashed RESERVED!
            if owner.get("kind") == "seat_lease":
                r_pid, r_ticks = owner.get("runner_pid"), owner.get("runner_started")
                if isinstance(r_pid, int) and r_ticks and self._pid_start(r_pid) == str(r_ticks):
                    active.append(job_id)
                    continue
                if all(e["state"] == "RESERVED" for e in entries) and not r_pid:
                    c_pid, c_ticks = owner.get("creator_pid"), owner.get("creator_started")
                    if isinstance(c_pid, int) and c_ticks and self._pid_start(c_pid) == str(c_ticks):
                        active.append(job_id)
                        continue
                    if self.release_job_slots(job_id, entries, never_started=True):
                        released.append(job_id)
                    else:
                        held_unknown.append(job_id)
                    continue
                if self.release_job_slots(job_id, entries, terminate=False, never_started=False):
                    released.append(job_id)
                else:
                    held_unknown.append(job_id)
                continue
            st = stores.get(str(owner.get("project_db"))) if owner.get("project_db") is not None else None
            job_row = st.conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone() if st else None
            jdir = Path(owner["job_dir"]) if owner.get("job_dir") else None
            # Only treat RESERVED slots as never-started if atomic O_CREAT|O_EXCL fence succeeds!
            if all(e["state"] == "RESERVED" for e in entries) and (job_row is None or job_row["status"] in ("CREATED", "SUBMITTING", "FAILED", "CANCELLED")):
                fenced = True if jdir is None else try_fence_launch(jdir, "fenced-by-gpu-reconcile")
                if fenced:
                    live_all = self.slots_for_job(job_id)
                    if live_all and all(s["state"] == "RESERVED" for s in live_all):
                        if self.release_job_slots(job_id, entries, never_started=True):
                            released.append(job_id)
                            continue
            if job_row is not None and job_row["status"] == "RUNNING":
                r_pid, r_ticks = owner.get("runner_pid"), owner.get("runner_started")
                if isinstance(r_pid, int) and r_ticks and self._pid_start(r_pid) == str(r_ticks):
                    active.append(job_id)
                    continue
            if self.release_job_slots(job_id, entries, terminate=False, never_started=False):
                released.append(job_id)
            else:
                held_unknown.append(job_id)
        held_by_job: dict[str, set[str]] = {}
        for e in self.list_slots():
            held_by_job.setdefault(e["job_id"], set()).add(e["uuid"])
        for st in stores.values():
            for r in st.conn.execute("SELECT job_id, resources_json FROM jobs WHERE status='RUNNING'").fetchall():
                gres = strict_json_loads(r["resources_json"], require_object=True).get("gpu")
                if gres is not None:
                    want_cnt = max(1, int(gres.get("count") or 1)) if isinstance(gres, Mapping) else 1
                    if len(held_by_job.get(r["job_id"], ())) < want_cnt:
                        missing_slots.append(r["job_id"])
        return {"released": released, "held_unknown": held_unknown, "active": active, "missing_slots": missing_slots}


__all__ = ["GpuAllocator", "current_boot_id", "default_compute_apps_probe", "default_device_probe", "try_fence_launch"]
