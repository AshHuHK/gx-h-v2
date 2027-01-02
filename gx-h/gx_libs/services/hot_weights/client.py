"""Thin client with serialized on-demand startup for local Unix-socket HotWeightsServer."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping

from .server import normalize_socket_path


class HotWeightsClient:
    def __init__(
        self,
        socket_path: Path | str,
        *,
        service_name: str = "hot_weights",
        handler: str = "echo",
        idle_seconds: float = 300.0,
        gpu_slots_db: Path | str | None = None,
        need_mib: int = 8192,
        use_gpu: bool = True,
        gpu_uuid: str | None = None,
        python_exe: str | None = None,
        auto_start: bool = True,
    ) -> None:
        self.requested_socket_path = Path(socket_path).resolve()
        self.socket_path = normalize_socket_path(socket_path)
        self.lock_path = Path(f"{self.socket_path}.lock")
        self.meta_path = Path(f"{self.socket_path}.meta.json")
        self.start_lock_path = Path(f"{self.socket_path}.start.lock")
        self.service_name = service_name
        self.handler = handler
        self.idle_seconds = float(idle_seconds)
        self.gpu_slots_db = str(Path(gpu_slots_db).resolve()) if gpu_slots_db else None
        self.need_mib = int(need_mib)
        self.use_gpu = bool(use_gpu)
        self.gpu_uuid = str(gpu_uuid).strip() if gpu_uuid and str(gpu_uuid).strip() else None
        self.python_exe = python_exe or sys.executable
        self.auto_start = bool(auto_start)
        self._proc: subprocess.Popen[Any] | None = None

    def _reap_proc(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            self._proc = None

    def _daemon_lock_held(self) -> bool:
        """True iff a live HotWeightsServer process holds the per-socket exclusive lock (even while busy inferring!)."""
        if not self.lock_path.exists():
            return False
        try:
            with self.lock_path.open("a+") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
        except OSError:
            return False

    def _rpc(self, req: Mapping[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(float(timeout))
            s.connect(str(self.socket_path))
            s.sendall((json.dumps(dict(req), ensure_ascii=False) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                data = s.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
        return json.loads(b"".join(chunks).decode("utf-8"))

    def is_alive(self) -> bool:
        self._reap_proc()
        if self._daemon_lock_held():
            return True
        if not self.socket_path.exists():
            return False
        try:
            return bool(self._rpc({"op": "health"}, timeout=2.0).get("ok"))
        except OSError:
            self._reap_proc()
            return False

    def _read_meta(self) -> dict[str, Any]:
        if not self.meta_path.is_file():
            return {}
        try:
            doc = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                return {}
            pid = doc.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return {}
            try:
                os.kill(pid, 0)
            except OSError:
                return {}
            return doc
        except Exception:
            return {}

    def ensure_started(self, *, startup_timeout: float = 15.0, expected_fingerprint: str | None = None) -> dict[str, Any]:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        with self.start_lock_path.open("a+") as sfh:
            fcntl.flock(sfh.fileno(), fcntl.LOCK_EX)
            try:
                if self._daemon_lock_held():
                    # Wait up to startup_timeout for an initializing daemon to bind & publish meta; try fast status RPC first!
                    deadline_live = time.monotonic() + float(startup_timeout)
                    live_st: dict[str, Any] | None = None
                    while time.monotonic() < deadline_live:
                        if not self._daemon_lock_held():
                            break
                        if self.socket_path.exists():
                            try:
                                live_st = self._rpc({"op": "status"}, timeout=0.6)
                                break
                            except OSError:
                                meta_live = self._read_meta()
                                if meta_live.get("ok"):
                                    live_st = {**meta_live, "busy": True}
                                    break
                        time.sleep(0.05)
                    if live_st is None and self._daemon_lock_held():
                        meta_live = self._read_meta()
                        live_st = {"ok": True, "service": self.service_name, "busy": True, **{k: v for k, v in meta_live.items() if k in ("gpu_uuid", "device", "bf16_supported", "handler_fp", "pid")}}
                    if live_st is not None and self._daemon_lock_held():
                        if expected_fingerprint and live_st.get("handler_fp") != expected_fingerprint:
                            if live_st.get("busy"):
                                return {"ok": False, "error": "stale_busy_daemon"}
                            try:
                                self._rpc({"op": "shutdown"}, timeout=2.0)
                            except OSError:
                                pass
                            stop_dl = time.monotonic() + 5.0
                            while self._daemon_lock_held() and time.monotonic() < stop_dl:
                                time.sleep(0.05)
                            if self._daemon_lock_held():
                                return {"ok": False, "error": "stale_daemon_shutdown_timeout"}
                        else:
                            return live_st
                hroot = str(Path(__file__).resolve().parents[3])
                try:
                    from gx_libs.services.station_discovery import domain_library_paths
                    extra_pp = domain_library_paths()
                except Exception:
                    extra_pp = []
                pp_parts = [hroot, *extra_pp, *(x for x in (os.environ.get("PYTHONPATH") or "").split(os.pathsep) if x)]
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join(dict.fromkeys(pp_parts))}
                cmd = [
                    self.python_exe, "-B", "-m", "gx_libs.services.hot_weights.server",
                    "--socket", str(self.socket_path),
                    "--service-name", self.service_name,
                    "--handler", self.handler,
                    "--idle-seconds", str(self.idle_seconds),
                    "--need-mib", str(self.need_mib),
                ]
                if self.gpu_slots_db:
                    cmd.extend(["--gpu-slots-db", self.gpu_slots_db])
                if self.gpu_uuid:
                    cmd.extend(["--gpu-uuid", self.gpu_uuid])
                if not self.use_gpu:
                    cmd.append("--no-gpu")
                err_tf = tempfile.TemporaryFile(mode="w+b")
                proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_tf, start_new_session=True)
                self._proc = proc
                deadline = time.monotonic() + float(startup_timeout)
                try:
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            err_tf.seek(0)
                            err_txt = err_tf.read(2000).decode("utf-8", errors="replace").strip()
                            self._reap_proc()
                            raise RuntimeError(f"HotWeightsServer exited early (rc={proc.returncode}): {err_txt}")
                        if self.socket_path.exists():
                            try:
                                st = self._rpc({"op": "status"}, timeout=2.0)
                                if st.get("ok"):
                                    if expected_fingerprint and st.get("handler_fp") != expected_fingerprint:
                                        try:
                                            self._rpc({"op": "shutdown"}, timeout=2.0)
                                        except OSError:
                                            pass
                                        try:
                                            proc.wait(timeout=3.0)
                                        except Exception:
                                            try:
                                                proc.terminate()
                                                proc.wait(timeout=2.0)
                                            except Exception:
                                                pass
                                        self._reap_proc()
                                        return {"ok": False, "error": "restarted_daemon_fingerprint_mismatch"}
                                    return st
                            except OSError:
                                pass
                        time.sleep(0.05)
                    err_tf.seek(0)
                    err_txt = err_tf.read(2000).decode("utf-8", errors="replace").strip()
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
                    self._reap_proc()
                    raise TimeoutError(f"HotWeightsServer failed to start on {self.socket_path} within {startup_timeout}s: {err_txt}")
                finally:
                    err_tf.close()
            finally:
                fcntl.flock(sfh.fileno(), fcntl.LOCK_UN)

    def status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return self._rpc({"op": "status"}, timeout=timeout)

    def infer(self, payload: Mapping[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        if not self._daemon_lock_held() or not self.socket_path.exists():
            if not self.auto_start:
                raise OSError(f"HotWeightsServer not running on {self.socket_path} (auto_start=False)")
            self.ensure_started()
        return self._rpc({"op": "infer", "payload": dict(payload)}, timeout=timeout)

    def shutdown(self) -> dict[str, Any]:
        if not self.socket_path.exists():
            res: dict[str, Any] = {"ok": True, "already_stopped": True}
        else:
            try:
                res = self._rpc({"op": "shutdown"}, timeout=5.0)
            except OSError:
                res = {"ok": True, "already_stopped": True}
        if self._proc is not None:
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
            self._reap_proc()
        return res


def connect_station_hot_weights(
    service_name: str = "bio_score_variants",
    *,
    station_home: Path | str | None = None,
    socket_path: Path | str | None = None,
    auto_start: bool = False,
) -> HotWeightsClient | None:
    """Connect to a live station-owned HotWeightsServer if available (auto_start=False by default)."""
    if os.environ.get("GX_HOT_WEIGHTS") == "0":
        return None
    sock: Path | None = None
    if socket_path is not None and str(socket_path).strip():
        sock = Path(socket_path)
    elif env_sock := (os.environ.get("GX_HOT_WEIGHTS_SOCKET") or "").strip():
        sock = Path(env_sock)
    else:
        st_raw = str(station_home) if station_home is not None else (os.environ.get("GX_STATION_HOME") or "")
        if st_raw.strip():
            sock = Path(st_raw).expanduser().resolve() / "hot_weights" / f"{service_name}.sock"
    if sock is None:
        return None
    cli = HotWeightsClient(sock, service_name=service_name, use_gpu=True, auto_start=bool(auto_start))
    return cli if cli.is_alive() else None


def ensure_method_hot_weights(
    *,
    station_home: str,
    hw_cfg: Mapping[str, Any],
    method_id: str,
    worker_gpu_mib: int,
    gpu_allocator: Any = None,
    python_exe: str | None = None,
) -> dict[str, Any] | None:
    """Peripheral host-owned startup with VRAM co-tenancy check (avoids 24-32 GiB self-preemption)."""
    need_mib = int(hw_cfg.get("need_mib") or 10240)
    svc_name = str(hw_cfg.get("service_name") or method_id.replace("@", "_")).strip()
    target_gpu_uuid: str | None = None
    devs: list[Mapping[str, Any]] = []
    # Co-tenancy safety & 1-8 GPU least-loaded placement using existing GpuAllocator state
    if gpu_allocator is not None:
        try:
            probe_fn = getattr(gpu_allocator, "_device_probe", None)
            raw = probe_fn(1.5) if callable(probe_fn) else None
            devs = [d for d in (raw.get("devices") or ()) if isinstance(d, Mapping)] if isinstance(raw, Mapping) and raw.get("ok") is True else []
            if devs:
                max_total = max(int(d.get("memory_total_mib") or d.get("total_mib") or 0) for d in devs)
                if max_total > 0 and max_total < (need_mib + int(worker_gpu_mib) + 8192):
                    return None
                if len(devs) > 1:
                    slots = list(gpu_allocator.list_slots()) if hasattr(gpu_allocator, "list_slots") else []
                    active_non_svc: dict[str, int] = {}
                    has_my_svc: set[str] = set()
                    for sl in slots:
                        su = str(sl.get("uuid") or "")
                        meta = sl.get("owner") if isinstance(sl.get("owner"), Mapping) else (sl.get("owner_meta") if isinstance(sl.get("owner_meta"), Mapping) else {})
                        if meta.get("kind") == "service_lease" and meta.get("service") == svc_name:
                            has_my_svc.add(su)
                        elif meta.get("kind") != "service_lease":
                            active_non_svc[su] = active_non_svc.get(su, 0) + 1
                    elig = []
                    for d in devs:
                        du = str(d.get("uuid") or "")
                        if not du:
                            continue
                        tot_m = int(d.get("memory_total_mib") if d.get("memory_total_mib") is not None else (d.get("total_mib") if d.get("total_mib") is not None else 0))
                        raw_free = d.get("memory_free_mib") if d.get("memory_free_mib") is not None else d.get("free_mib")
                        free_m = int(raw_free) if raw_free is not None else tot_m
                        req_free = (int(worker_gpu_mib) + 4096) if du in has_my_svc else (need_mib + int(worker_gpu_mib) + 4096)
                        if tot_m >= (need_mib + int(worker_gpu_mib) + 8192) and free_m >= req_free:
                            elig.append(d)
                    if elig:
                        # Prefer an idle already-warm GPU with sufficient free VRAM, else fewest active jobs & most free VRAM
                        elig.sort(
                            key=lambda d: (
                                active_non_svc.get(str(d["uuid"]), 0),
                                0 if str(d["uuid"]) in has_my_svc else 1,
                                -int(d.get("memory_free_mib") or d.get("free_mib") or 0),
                            )
                        )
                        target_gpu_uuid = str(elig[0]["uuid"])
        except Exception:
            pass
    sock_stem = svc_name
    if target_gpu_uuid:
        g_short = target_gpu_uuid.replace("GPU-", "").replace("-", "")[:12]
        sock_stem = f"{svc_name}_{g_short}"
    sock_p = Path(station_home).expanduser().resolve() / "hot_weights" / f"{sock_stem}.sock"
    gpu_db = (
        str(gpu_allocator.path.resolve())
        if (gpu_allocator is not None and getattr(gpu_allocator, "path", None))
        else (os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db")
    )
    idle_s = float(os.environ.get("GX_HOT_WEIGHTS_IDLE_SECONDS") or hw_cfg.get("idle_seconds") or 1800.0)
    expected_fp: str | None = None
    fp_spec = str(hw_cfg.get("fingerprint_fn") or "").strip()
    if ":" in fp_spec:
        try:
            import importlib
            from ..station_discovery import domain_library_paths
            for lp in domain_library_paths():
                if lp not in sys.path:
                    sys.path.insert(0, lp)
            mod_n, fn_n = fp_spec.split(":", 1)
            expected_fp = str(getattr(importlib.import_module(mod_n), fn_n)() or "") or None
        except Exception:
            expected_fp = None
    cli = HotWeightsClient(
        sock_p,
        service_name=svc_name,
        handler=str(hw_cfg["handler"]),
        idle_seconds=idle_s,
        gpu_slots_db=gpu_db,
        need_mib=need_mib,
        use_gpu=True,
        gpu_uuid=target_gpu_uuid,
        python_exe=python_exe or sys.executable,
    )
    st = cli.ensure_started(startup_timeout=30.0, expected_fingerprint=expected_fp)
    if not st.get("ok"):
        return None
    if st.get("device") not in ("cuda", None):
        return None
    return {"socket": str(cli.socket_path), "gpu_uuid": st.get("gpu_uuid")}
