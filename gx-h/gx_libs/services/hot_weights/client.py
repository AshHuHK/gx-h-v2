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
        python_exe: str | None = None,
        auto_start: bool = True,
    ) -> None:
        self.requested_socket_path = Path(socket_path).resolve()
        self.socket_path = normalize_socket_path(socket_path)
        self.lock_path = Path(f"{self.socket_path}.lock")
        self.start_lock_path = Path(f"{self.socket_path}.start.lock")
        self.service_name = service_name
        self.handler = handler
        self.idle_seconds = float(idle_seconds)
        self.gpu_slots_db = str(Path(gpu_slots_db).resolve()) if gpu_slots_db else None
        self.need_mib = int(need_mib)
        self.use_gpu = bool(use_gpu)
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

    def ensure_started(self, *, startup_timeout: float = 15.0) -> dict[str, Any]:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        with self.start_lock_path.open("a+") as sfh:
            fcntl.flock(sfh.fileno(), fcntl.LOCK_EX)
            try:
                if self._daemon_lock_held():
                    # Daemon is already live (possibly busy serving a long infer); wait for socket readiness, NEVER duplicate!
                    deadline_live = time.monotonic() + float(startup_timeout)
                    while time.monotonic() < deadline_live:
                        if self.socket_path.exists():
                            try:
                                return self._rpc({"op": "status"}, timeout=min(5.0, max(0.5, deadline_live - time.monotonic())))
                            except OSError:
                                if not self._daemon_lock_held():
                                    break
                        time.sleep(0.05)
                    if self._daemon_lock_held():
                        return {"ok": True, "service": self.service_name, "busy": True}
                hroot = str(Path(__file__).resolve().parents[3])
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{hroot}:{os.environ.get('PYTHONPATH', '')}".rstrip(":")}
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
