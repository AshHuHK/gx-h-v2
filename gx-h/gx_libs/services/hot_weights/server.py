"""On-demand local Unix-socket hot-weights inference daemon with GpuAllocator lease, idle release & preemption."""
from __future__ import annotations

import argparse
import fcntl
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import threading
import time
from typing import Any, Callable, Mapping

from gx_core.capabilities import procs
from gx_core.v2.gpu_allocator import GpuAllocator


def normalize_socket_path(socket_path: Path | str) -> Path:
    """Keep AF_UNIX socket + lockfile paths well within Linux's 108-byte sun_path limit."""
    p = Path(socket_path).resolve()
    raw = str(p).encode("utf-8")
    if len(raw) <= 100:
        return p
    return Path(f"/tmp/gx_hw_{os.getuid()}_{hashlib.sha256(raw).hexdigest()[:16]}.sock")


def _load_handler_factory(spec: str) -> Callable[[], Callable[[Mapping[str, Any]], dict[str, Any]]]:
    """Return a lazy factory so CUDA/model init runs ONLY AFTER GPU allocation & CUDA_VISIBLE_DEVICES."""
    if spec == "echo":
        return lambda: (lambda payload: {"echo": dict(payload), "pid": os.getpid(), "cuda_visible": os.environ.get("CUDA_VISIBLE_DEVICES")})
    if ":" not in spec:
        raise ValueError(f"handler must be 'echo' or 'module.path:factory', got {spec!r}")
    mod_name, attr = spec.split(":", 1)

    def _build() -> Callable[[Mapping[str, Any]], dict[str, Any]]:
        obj = getattr(importlib.import_module(mod_name), attr)
        built = obj() if callable(obj) else obj
        if not callable(built):
            raise TypeError(f"handler factory {spec!r} did not return a callable")
        return built

    return _build


class HotWeightsServer:
    """Keeps loaded model weights warm on a local 0600 Unix socket, auto-exits when idle, yields on SIGTERM."""

    def __init__(
        self,
        socket_path: Path | str,
        *,
        service_name: str = "hot_weights",
        handler: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
        handler_factory: Callable[[], Callable[[Mapping[str, Any]], dict[str, Any]]] | None = None,
        idle_seconds: float = 300.0,
        gpu_slots_db: Path | str | None = None,
        need_mib: int = 8192,
        use_gpu: bool = True,
        gpu_uuid: str | None = None,
        allocator: GpuAllocator | None = None,
    ) -> None:
        if handler is None and handler_factory is None:
            raise ValueError("HotWeightsServer requires handler or handler_factory")
        self.requested_socket_path = Path(socket_path).resolve()
        self.socket_path = normalize_socket_path(socket_path)
        self.lock_path = Path(f"{self.socket_path}.lock")
        self.service_name = service_name
        self.handler: Callable[[Mapping[str, Any]], dict[str, Any]] | None = handler
        self._handler_factory = handler_factory
        self.idle_seconds = max(0.2, float(idle_seconds))
        self.need_mib = int(need_mib)
        self.use_gpu = bool(use_gpu)
        self.gpu_uuid = str(gpu_uuid).strip() if gpu_uuid and str(gpu_uuid).strip() else None
        self._owns_allocator = allocator is None and self.use_gpu
        self.allocator = allocator or (
            GpuAllocator(gpu_slots_db or Path(os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db"))
            if self.use_gpu else None
        )
        self.job_id = f"svc:{service_name}:{os.getpid()}"
        self.gpu_lease: dict[str, Any] | None = None
        self.meta_path = Path(f"{self.socket_path}.meta.json")
        self._device: str = "cpu"
        self._bf16_supported: bool = False
        self._handler_fp: str | None = None
        self._stop = False
        self._last_active = time.monotonic()
        self._req_count = 0

    def _detect_device_caps(self) -> None:
        if not self.use_gpu:
            self._device = "cpu"
            self._bf16_supported = False
            return
        try:
            import torch  # type: ignore
            if torch.cuda.is_available():
                self._device = "cuda"
                self._bf16_supported = bool(torch.cuda.is_bf16_supported())
                return
        except Exception:
            pass
        self._device = "cpu"
        self._bf16_supported = False

    def _status_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": self.service_name,
            "pid": os.getpid(),
            "job_id": self.job_id,
            "gpu_uuid": (self.gpu_lease or {}).get("uuid"),
            "device": self._device,
            "bf16_supported": self._bf16_supported,
            **({"handler_fp": self._handler_fp} if self._handler_fp else {}),
            "requests": self._req_count,
            "idle_seconds": round(time.monotonic() - self._last_active, 3),
            "idle_limit": self.idle_seconds,
        }

    def _acquire_gpu(self) -> None:
        if not self.use_gpu or self.allocator is None:
            return
        pid = os.getpid()
        pstart = procs.process_start_ticks(pid, raise_unreadable=False)
        lease = self.allocator.acquire(
            self.job_id,
            self.need_mib,
            expected_uuid=self.gpu_uuid,
            owner_meta={
                "kind": "service_lease",
                "service": self.service_name,
                "pid": pid,
                "pgid": os.getpgrp(),
                "pid_start": pstart,
                "runner_pid": pid,
                "runner_started": pstart,
                "reclaimable": True,
            },
        )
        # Retain lease IMMEDIATELY upon reservation so finally() always cleans up even if bind_job_slots fails!
        self.gpu_lease = lease
        self.allocator.bind_job_slots(
            self.job_id, list(lease.get("slots") or [lease]),
            {"state": "ACTIVE", "pid": pid, "pgid": os.getpgrp(), "pid_start": pstart},
            state="RUNNING",
        )
        os.environ["CUDA_VISIBLE_DEVICES"] = str(lease["uuid"])

    def _dispose_handler(self) -> bool:
        """Deterministically dispose handler-owned model weights & factory refs BEFORE releasing GPU lease."""
        h = self.handler
        self.handler = None
        self._handler_factory = None
        disposed_ok = True
        if h is not None:
            for mname in ("unload", "close"):
                fn = getattr(h, mname, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        disposed_ok = False
            del h
        gc.collect()
        if self.use_gpu:
            try:
                import torch  # type: ignore
                if torch.cuda.is_available():
                    torch.cuda.synchronize()
                    torch.cuda.empty_cache()
            except Exception:
                pass
        return disposed_ok

    def _release_gpu(self) -> None:
        if self.allocator is None:
            self._dispose_handler()
            return
        try:
            disposed_ok = self._dispose_handler()
            if disposed_ok and self.gpu_lease is not None:
                tok = str(self.gpu_lease.get("token") or "")
                if tok and self.allocator.slots_for_job(self.job_id):
                    with self.allocator._tx():
                        self.allocator.conn.execute("DELETE FROM gpu_slots WHERE job_id=? AND token=?", (self.job_id, tok))
        finally:
            self.gpu_lease = None
            if self._owns_allocator:
                try:
                    self.allocator.close()
                except Exception:
                    pass

    def _handle_req(self, req: Mapping[str, Any]) -> dict[str, Any]:
        op = str(req.get("op") or "infer").strip().lower()
        if op == "health":
            return {
                "ok": True,
                "service": self.service_name,
                "pid": os.getpid(),
                "gpu_uuid": (self.gpu_lease or {}).get("uuid"),
                "device": self._device,
                "bf16_supported": self._bf16_supported,
                **({"handler_fp": self._handler_fp} if self._handler_fp else {}),
            }
        if op == "status":
            return self._status_payload()
        if op in ("unload", "shutdown"):
            self._stop = True
            return {"ok": True, "stopping": True}
        if op == "infer":
            assert self.handler is not None
            self._last_active = time.monotonic()
            self._req_count += 1
            payload = req.get("payload") if isinstance(req.get("payload"), Mapping) else {}
            try:
                res = self.handler(payload)
            finally:
                # Refresh AFTER inference finishes so long compute never consumes the idle timeout!
                self._last_active = time.monotonic()
            return {"ok": True, "result": res}
        return {"ok": False, "error": f"unknown op: {op!r}"}

    def _serve_one(self, conn: socket.socket) -> None:
        """Handle a single connection in an isolated stack frame so idle server never retains req/resp refs."""
        with conn:
            try:
                conn.settimeout(10.0)
                chunks: list[bytes] = []
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
                    if b"\n" in data:
                        break
                raw = b"".join(chunks).strip()
                if not raw:
                    return
                try:
                    req = json.loads(raw.decode("utf-8"))
                    resp = self._handle_req(req if isinstance(req, Mapping) else {})
                except Exception as exc:
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    wire = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                except Exception as exc:
                    wire = (json.dumps({"ok": False, "error": f"response_encode_error:{type(exc).__name__}: {exc}"}) + "\n").encode("utf-8")
                conn.sendall(wire)
            except OSError:
                return

    def serve_forever(self) -> int:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = self.lock_path.open("a+")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            # Another live HotWeightsServer already owns this socket; exit cleanly without clobbering it!
            return 0
        srv: socket.socket | None = None
        sel: selectors.BaseSelector | None = None
        prev_term = prev_int = None
        sigs_installed = False

        def _on_sig(_signum: int, _frame: Any) -> None:
            self._stop = True

        try:
            # Immediately remove any stale socket/meta left by a prior SIGKILL before GPU/model init!
            try:
                self.meta_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                self.socket_path.unlink(missing_ok=True)
            except OSError:
                pass
            if threading.current_thread() is threading.main_thread():
                prev_term = signal.signal(signal.SIGTERM, _on_sig)
                prev_int = signal.signal(signal.SIGINT, _on_sig)
                sigs_installed = True
            # 1. Allocate GPU & assign CUDA_VISIBLE_DEVICES BEFORE constructing/loading model handler!
            self._acquire_gpu()
            self._detect_device_caps()
            if self.handler is None and self._handler_factory is not None:
                self.handler = self._handler_factory()
            fp_fn = getattr(self.handler, "fingerprint", None)
            if callable(fp_fn):
                try:
                    self._handler_fp = str(fp_fn() or "") or None
                except Exception:
                    self._handler_fp = None
            # 2. Bind local 0600 Unix socket while holding exclusive per-socket lockfile
            if self.socket_path.exists():
                self.socket_path.unlink(missing_ok=True)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            srv.listen(16)
            srv.setblocking(False)
            try:
                tmp_m = Path(f"{self.meta_path}.{os.getpid()}.tmp")
                tmp_m.write_text(json.dumps(self._status_payload(), ensure_ascii=False) + "\n", encoding="utf-8")
                os.chmod(tmp_m, 0o600)
                os.replace(tmp_m, self.meta_path)
            except OSError:
                pass
            sel = selectors.DefaultSelector()
            sel.register(srv, selectors.EVENT_READ)
            self._last_active = time.monotonic()
            while not self._stop:
                rem = self.idle_seconds - (time.monotonic() - self._last_active)
                if rem <= 0:
                    break
                events = sel.select(timeout=min(0.2, rem))
                for _key, _mask in events:
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        continue
                    self._serve_one(conn)
            return 0
        finally:
            try:
                if sigs_installed:
                    signal.signal(signal.SIGTERM, prev_term)
                    signal.signal(signal.SIGINT, prev_int)
                if sel is not None:
                    try:
                        sel.close()
                    except Exception:
                        pass
                if srv is not None:
                    try:
                        srv.close()
                    except Exception:
                        pass
                    try:
                        self.socket_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                try:
                    self.meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
            finally:
                try:
                    self._release_gpu()
                finally:
                    try:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_fh.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--socket", required=True)
    ap.add_argument("--service-name", default="hot_weights")
    ap.add_argument("--handler", default="echo")
    ap.add_argument("--idle-seconds", type=float, default=300.0)
    ap.add_argument("--gpu-slots-db", default=None)
    ap.add_argument("--need-mib", type=int, default=8192)
    ap.add_argument("--gpu-uuid", default=None)
    ap.add_argument("--no-gpu", action="store_true")
    args = ap.parse_args(argv)
    srv = HotWeightsServer(
        args.socket,
        service_name=args.service_name,
        handler_factory=_load_handler_factory(args.handler),
        idle_seconds=args.idle_seconds,
        gpu_slots_db=args.gpu_slots_db,
        need_mib=args.need_mib,
        use_gpu=not args.no_gpu,
        gpu_uuid=args.gpu_uuid,
    )
    return srv.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
