"""Isolated autonomous research workstation, Clash-enforced fetch, and local GX bridge (Phase 24)."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import sqlite3
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import uuid

from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..errors import ProxyUnavailable, SchemaInvalid, ScopeDenied, UpstreamError
from ..persistence import store
from . import profiles, workspace_objects, workspace_steps


class HTTPFetchError(ConnectionError):
    """Structured HTTP status error raised by `_open_via_mandatory_proxy` (preserving ConnectionError compatibility)."""

    def __init__(self, status_code: int, url: str) -> None:
        self.status_code = int(status_code)
        self.url = url
        super().__init__(f"HTTP error {self.status_code} fetching {self.url}")


def _translate_network_fetch_error(exc: Exception, url: str, *, proxy_stage: bool = False) -> ProxyUnavailable | UpstreamError:
    """Translate network/proxy transport errors into recoverable GX protocol errors (never local I/O errors)."""
    safe_url = redact_url(str(url or ""))
    if isinstance(exc, HTTPFetchError):
        return UpstreamError(
            f"HTTP {exc.status_code} fetching {exc.url}",
            details={
                "reason": "http_error",
                "status_code": exc.status_code,
                "url": exc.url,
                "recovery_hint": "Verify the URL or try an alternative public mirror/endpoint; do not retry identical 4xx URLs.",
            },
        )
    if proxy_stage:
        return ProxyUnavailable(
            f"Mandatory Clash proxy unavailable while fetching {safe_url}: {type(exc).__name__}",
            details={
                "reason": "proxy_unavailable",
                "url": safe_url,
                "recovery_hint": "Stop outbound fetch attempts until the Clash proxy is reachable.",
            },
        )
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return UpstreamError(
            f"Timeout fetching {safe_url}",
            details={
                "reason": "fetch_timeout",
                "url": safe_url,
                "recovery_hint": "The remote server timed out via Clash; retry once or use an alternative source/endpoint.",
            },
        )
    return UpstreamError(
        f"Network error ({type(exc).__name__}) fetching {safe_url}",
        details={
            "reason": "network_error",
            "url": safe_url,
            "recovery_hint": "Remote network transfer failed; verify endpoint reachability or choose another source.",
        },
    )

EXEC_TOOL = "gx_exec"
FETCH_TOOL = "gx_fetch"
RUN_STEP_TOOL = "gx_run_step"

_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "auth", "authorization", "key", "api_key", "apikey",
    "secret", "sig", "signature", "x-amz-signature", "x-amz-security-token",
    "x-amz-credential", "password", "passwd", "pwd", "cookie", "session",
})
_DEFAULT_EXEC_TIMEOUT_S = 300
_MAX_EXEC_TIMEOUT_S = 1800
_MAX_OUTPUT_CHARS = 32_000


def redact_url(url: str) -> str:
    """Strip userinfo credentials and redact sensitive query parameter values."""
    parts = urlsplit(str(url))
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if parts.query:
        redacted_q = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                fp = hashlib.sha256(v.encode("utf-8")).hexdigest()[:12]
                redacted_q.append((k, f"<redacted:{fp}>"))
            else:
                redacted_q.append((k, v))
        query = urlencode(redacted_q)
    else:
        query = ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def redact_urls_in_text(text: str) -> str:
    """Redact credentials and sensitive query parameters in every URL embedded inside arbitrary error prose."""
    from ..hostobs.native_app_server import _OUTPUT_URL

    def _sub(match: re.Match[str]) -> str:
        raw = match.group(0)
        if "://" not in raw:
            return "<redacted-url>"
        try:
            return redact_url(raw)
        except ValueError:
            return "<redacted-url>"

    return _OUTPUT_URL.sub(_sub, str(text))


def _mapped_uid_ranges() -> list[tuple[int, int]]:
    """Read kernel-mapped UID intervals `[lo, hi]` from `/proc/self/uid_map`."""
    ranges: list[tuple[int, int]] = []
    try:
        for line in Path("/proc/self/uid_map").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                start = int(parts[0])
                length = int(parts[2])
                if length > 0:
                    ranges.append((start, start + length - 1))
    except OSError:
        return [(0, 4_294_967_294)]
    return ranges or [(0, 4_294_967_294)]


def _seat_uid_pool(*, blind: bool) -> tuple[int, int]:
    """Return a wide non-system `(lo, hi)` kernel UID pool validated against `/proc/self/uid_map`.

    Standard Linux hosts (`0..4294967294`) receive 100,000,000 ordinary seats (`200_000_000..299_999_999`)
    and 100,000,000 blind seats (`300_000_000..399_999_999`) — avoiding `/etc/passwd`, `nobody`, and
    container subuid defaults while never exhausting over host lifetime.
    """
    mapped = _mapped_uid_ranges()
    pref = (300_000_000, 399_999_999) if blind else (200_000_000, 299_999_999)
    if any(lo <= pref[0] and hi >= pref[1] for lo, hi in mapped):
        return pref
    # Constrained userns fallback: carve upper mapped range cleanly above UID 10000.
    best_lo, best_hi = max(mapped, key=lambda r: r[1] - r[0])
    start = max(best_lo, 10_000)
    span = best_hi - start
    if span < 200:
        raise ScopeDenied(
            "Kernel uid_map has insufficient unprivileged UID range for seat isolation",
            details={"reason": "workstation_isolation_unavailable"},
        )
    mid = start + span // 2
    return (mid + 1, best_hi) if blind else (start, mid)


def _db_identity(conn: sqlite3.Connection | None) -> str:
    """Stable host-scoped database identity so separate state DBs (and closed/reused in-memory DBs) NEVER collide."""
    if conn is None:
        return f"noconn:{os.getpid()}:{uuid.uuid4().hex}"
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        if row and row[2]:
            return str(Path(row[2]).resolve())
    except Exception:
        pass
    # In-memory DB: bind a unique persistent UUID in SQLite temp schema so closing conn A and
    # reusing Python's memory address `id(conn)` for conn B ALWAYS yields a distinct identity,
    # without leaving an implicit transaction open on default-isolation SQLite connections!
    try:
        was_in_tx = bool(conn.in_transaction)
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _gx_conn_identity (id TEXT NOT NULL)")
        cid_row = conn.execute("SELECT id FROM temp._gx_conn_identity LIMIT 1").fetchone()
        if cid_row is not None and cid_row[0]:
            return f"mem:{cid_row[0]}"
        new_id = uuid.uuid4().hex
        conn.execute("INSERT INTO temp._gx_conn_identity(id) VALUES(?)", (new_id,))
        if not was_in_tx and conn.in_transaction:
            conn.commit()
        return f"mem:{new_id}"
    except Exception:
        return f"mem:{os.getpid()}:{uuid.uuid4().hex}"


def _resolve_seat_ids(
    conn: sqlite3.Connection | None,
    *,
    run_id: str,
    scope: str,
    actor: str,
    blind: bool,
) -> tuple[int, int] | None:
    """When running as root, allocate a host-wide unique kernel (uid, gid=uid) per (DB, Run) and per blind seat.

    Stored in a single `0600 root:root` host registry (`/var/tmp/gx-workstations/.seat_ids.db`) covering
    the entire kernel UID/filesystem namespace so:
    1. Two independent state DBs on the same host NEVER allocate the same UID/GID.
    2. Wide 100M+ pools per class NEVER exhaust across historical runs.
    3. `gid = uid` enforces `0750`/`0550`/`0440 root:seat_gid` kernel read isolation between seats.
    """
    if os.geteuid() != 0:
        return None
    if os.environ.get("GX_WORKSTATION_ALLOW_ROOT_EXEC") == "1":
        return None
    db_id = _db_identity(conn)
    seat_key = f"{db_id}|blind:{run_id}:{scope}:{actor}" if blind else f"{db_id}|run:{run_id}"
    lo, hi = _seat_uid_pool(blind=blind)

    reg_path = Path(os.environ.get("GX_SEAT_UID_REGISTRY") or "/var/tmp/gx-workstations/.seat_ids.db")
    reg_path.parent.mkdir(mode=0o711, parents=True, exist_ok=True)
    os.chmod(reg_path.parent, 0o711)
    rconn = sqlite3.connect(str(reg_path), timeout=15.0, isolation_level=None)
    try:
        try:
            for suf in ("", "-wal", "-shm"):
                p = Path(str(reg_path) + suf)
                if p.exists() and not p.is_symlink():
                    os.chown(p, 0, 0)
                    os.chmod(p, 0o600)
        except OSError:
            pass
        rconn.execute("PRAGMA journal_mode=WAL")
        rconn.execute("PRAGMA busy_timeout=15000")
        rconn.execute(
            """CREATE TABLE IF NOT EXISTS host_seat_ids (
                   seat_key TEXT PRIMARY KEY,
                   uid INTEGER NOT NULL UNIQUE,
                   created_at TEXT NOT NULL
               )"""
        )
        row = rconn.execute("SELECT uid FROM host_seat_ids WHERE seat_key=?", (seat_key,)).fetchone()
        if row is not None:
            uid = int(row[0])
            return uid, uid
        rconn.execute("BEGIN IMMEDIATE")
        try:
            row = rconn.execute("SELECT uid FROM host_seat_ids WHERE seat_key=?", (seat_key,)).fetchone()
            if row is not None:
                rconn.execute("COMMIT")
                uid = int(row[0])
                return uid, uid
            max_row = rconn.execute(
                "SELECT COALESCE(MAX(uid), ?) FROM host_seat_ids WHERE uid>=? AND uid<=?",
                (lo - 1, lo, hi),
            ).fetchone()
            nxt = int(max_row[0]) + 1
            if nxt > hi:
                rconn.execute("ROLLBACK")
                raise ScopeDenied(
                    "Exhausted host workstation seat UID pool",
                    details={"reason": "workstation_isolation_unavailable"},
                )
            rconn.execute(
                "INSERT INTO host_seat_ids(seat_key, uid, created_at) VALUES(?,?,?)",
                (seat_key, nxt, clock.now_iso()),
            )
            rconn.execute("COMMIT")
        except Exception:
            try:
                rconn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        for suf in ("", "-wal", "-shm"):
            p = Path(str(reg_path) + suf)
            if p.exists() and not p.is_symlink():
                os.chown(p, 0, 0)
                os.chmod(p, 0o600)
        return nxt, nxt
    finally:
        rconn.close()


def _is_world_traversable(path: Path) -> bool:
    cur = path.resolve()
    for p in (cur, *cur.parents):
        try:
            st = p.stat()
        except OSError:
            return False
        if not (st.st_mode & 0o001):
            return False
    return True


def _walk_dir_fd_strict(root_dir: Path):
    """Yield `(dir_path, filenames, dirfd)` strictly via `dir_fd` + `O_NOFOLLOW` with ZERO silent `OSError` skips."""
    def _step(dir_path: Path, dirfd: int):
        sub_dirs: list[str] = []
        files: list[str] = []
        for name in os.listdir(dirfd):
            try:
                st = os.lstat(name, dir_fd=dirfd)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                sub_dirs.append(name)
            else:
                files.append(name)
        yield dir_path, files, dirfd
        for sub in sub_dirs:
            try:
                subfd = os.open(sub, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dirfd)
            except FileNotFoundError:
                continue
            try:
                yield from _step(dir_path / sub, subfd)
            finally:
                os.close(subfd)

    topfd = os.open(str(root_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield from _step(root_dir, topfd)
    finally:
        os.close(topfd)


def _enforce_projection_acl(root_dir: Path, gid: int) -> None:
    """Apply `0750`/`0550`/`0440 root:seat_gid` on root & read-only projections using dir_fd + O_NOFOLLOW."""
    resolved_root = root_dir.resolve()
    rfd = os.open(str(resolved_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(rfd, 0, gid)
        os.fchmod(rfd, 0o750)
    finally:
        os.close(rfd)
    for ro_name in ("objects", "runs", "pylib", "bin"):
        ro_dir = resolved_root / ro_name
        if not ro_dir.is_dir() or ro_dir.is_symlink():
            continue
        file_mode = 0o550 if ro_name == "bin" else 0o440
        for _dp, files, dirfd in _walk_dir_fd_strict(ro_dir):
            os.fchown(dirfd, 0, gid)
            os.fchmod(dirfd, 0o550)
            for fn in files:
                try:
                    st = os.lstat(fn, dir_fd=dirfd)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                ffd = os.open(fn, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dirfd)
                try:
                    os.fchown(ffd, 0, gid)
                    os.fchmod(ffd, file_mode)
                finally:
                    os.close(ffd)
    idx_file = resolved_root / "index.jsonl"
    if idx_file.is_file() and not idx_file.is_symlink():
        ffd = os.open(str(idx_file), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fchown(ffd, 0, gid)
            os.fchmod(ffd, 0o440)
        finally:
            os.close(ffd)
    state_file = resolved_root / ".projection_state.json"
    if state_file.is_file() and not state_file.is_symlink():
        ffd = os.open(str(state_file), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fchown(ffd, 0, 0)
            os.fchmod(ffd, 0o400)
        finally:
            os.close(ffd)


def _enforce_workstation_permissions(
    root_dir: Path,
    *,
    db_path: str | None,
    socket_path: Path | None,
    extra_sockets: Sequence[Path] = (),
    unpriv_ids: tuple[int, int] | None,
) -> bool:
    """Apply OS-level isolation when running as root:
    - Keep state DB (gx.db*) 0600 root:root and artifacts/ 0700 root:root (kernel-unreadable by seats).
    - Keep root_dir 0750 and objects/, runs/, bin/, pylib/, index.jsonl 0550/0440 root:seat_gid
      (kernel-immutable by this seat AND kernel-unreadable by any other seat).
    - Grant seat_uid:seat_gid ownership ONLY to work/, home/, tmp/, and its dedicated 0600 Unix socket.
    Returns True if unprivileged UID execution can traverse `root_dir.parent`.
    """
    if unpriv_ids is None or os.geteuid() != 0:
        return False
    uid, gid = unpriv_ids
    resolved_root = root_dir.resolve()

    # 1. Lock down host DB & raw artifact storage so unprivileged child can NEVER read/write them!
    if db_path:
        db_p = Path(db_path).resolve()
        for suf in ("", "-wal", "-shm"):
            f = Path(str(db_p) + suf)
            if f.exists() and not f.is_symlink():
                os.chmod(f, 0o600)
        art_dir = db_p.parent / "artifacts"
        if art_dir.is_dir() and not art_dir.is_symlink():
            os.chmod(art_dir, 0o700)

    # 2. Ensure ancestors above root_dir allow execute-only traverse (0o011) without listing.
    try:
        for parent in resolved_root.parents:
            if str(parent) in ("/", "/tmp", "/var", "/var/tmp", "/inspire", "/inspire/ssd"):
                break
            st = parent.stat()
            if st.st_uid == 0 and not (st.st_mode & 0o001):
                if (
                    str(parent).startswith(("/tmp/", "/var/tmp/gx-workstations"))
                    or parent.name in ("workstations", "state")
                    or (db_path and parent == Path(db_path).resolve().parent)
                    or (db_path and resolved_root.is_relative_to(Path(db_path).resolve().parent) and parent.is_relative_to(Path(db_path).resolve().parent))
                ):
                    os.chmod(parent, st.st_mode | 0o011)
    except OSError:
        pass

    if not _is_world_traversable(resolved_root.parent):
        return False

    # 3. Root-owned seat-GID-only read-only projections & shims (0750/0550/0440 root:seat_gid ->
    # kernel-immutable by this seat AND kernel-unreadable by any OTHER seat's UID/GID!).
    try:
        _enforce_projection_acl(resolved_root, gid)
    except OSError:
        return False

    # 4. Writable work/, home/, tmp/ owned exclusively by seat_uid:seat_gid via strict dir_fd + O_NOFOLLOW.
    try:
        for rw_name in ("work", "home", "tmp"):
            rw_dir = resolved_root / rw_name
            rw_dir.mkdir(parents=True, exist_ok=True)
            if rw_dir.is_symlink():
                return False
            for dp, files, dirfd in _walk_dir_fd_strict(rw_dir):
                os.fchown(dirfd, uid, gid)
                if dp == rw_dir:
                    os.fchmod(dirfd, 0o700)
                for fn in files:
                    try:
                        st = os.lstat(fn, dir_fd=dirfd)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISLNK(st.st_mode):
                        os.chown(fn, uid, gid, dir_fd=dirfd, follow_symlinks=False)
    except OSError:
        return False

    # 5. Bind Unix sockets (RPC + Clash proxy bridge) as host-owned `0660 root:seat_gid` inside 0711 dir
    #    so the executing seat can connect via seat_gid while NEVER owning/chmodding the socket itself!
    all_socks = [s for s in (socket_path, *extra_sockets) if s is not None and s.exists()]
    for sp in all_socks:
        try:
            os.chmod(sp.parent, 0o711)
            os.chown(sp, 0, gid)
            os.chmod(sp, 0o660)
        except OSError:
            return False
    return True


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _pid_in_subtree(peer_pid: int, root_pid: int) -> bool:
    """Verify via Linux `/proc/<pid>/stat` that `peer_pid` is `root_pid` or a descendant process."""
    cur = int(peer_pid)
    target = int(root_pid)
    if target <= 0 or cur <= 0:
        return False
    for _ in range(64):
        if cur == target:
            return True
        if cur <= 1:
            return False
        try:
            stat_text = Path(f"/proc/{cur}/stat").read_text(encoding="utf-8")
            after_comm = stat_text.rsplit(")", 1)[1].split()
            ppid = int(after_comm[1])
        except (OSError, IndexError, ValueError):
            return False
        if ppid == cur:
            return False
        cur = ppid
    return False


def _peer_authorized(
    sock: socket.socket,
    expected_ids: tuple[int, int] | None,
    *,
    allowed_root_pid: int | None = None,
) -> bool:
    """Verify connecting Unix-socket peer credentials (UID/GID + active child process subtree) via SO_PEERCRED.

    Enforces seat isolation on BOTH root hosts (distinct per-seat UID/GID + child subtree) AND non-root
    shared-UID hosts (only the session's active child process subtree or host PID itself may connect;
    sibling ordinary/blind seats running in separate child subtrees are rejected by kernel peer_pid!).
    """
    if not hasattr(socket, "SO_PEERCRED"):
        return True
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        peer_pid, peer_uid, peer_gid = struct.unpack("3i", raw)
    except OSError:
        return False
    if expected_ids is not None:
        exp_uid, exp_gid = expected_ids
        uid_ok = (peer_uid == exp_uid and peer_gid == exp_gid) or peer_uid == 0
    else:
        uid_ok = peer_uid == os.geteuid()
    if not uid_ok:
        return False
    if peer_pid == os.getpid():
        return True
    if allowed_root_pid is None:
        return False
    return _pid_in_subtree(peer_pid, allowed_root_pid)


def _relay_stream_sockets(
    sock_a: socket.socket,
    sock_b: socket.socket,
    *,
    stop_event: threading.Event | None = None,
    idle_timeout_s: float = 120.0,
) -> None:
    """Bounded bidirectional byte relay with half-close propagation and clean shutdown."""
    try:
        sock_a.setblocking(False)
        sock_b.setblocking(False)
        open_a = True
        open_b = True
        last_activity = time.monotonic()
        while open_a or open_b:
            if stop_event is not None and stop_event.is_set():
                break
            if time.monotonic() - last_activity > idle_timeout_s:
                break
            rlist = ([sock_a] if open_a else []) + ([sock_b] if open_b else [])
            if not rlist:
                break
            try:
                readable, _, _ = select.select(rlist, [], [], 0.25)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            last_activity = time.monotonic()
            for src in readable:
                dst = sock_b if src is sock_a else sock_a
                try:
                    chunk = src.recv(65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    if src is sock_a:
                        open_a = False
                    else:
                        open_b = False
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                else:
                    dst.settimeout(10.0)
                    try:
                        dst.sendall(chunk)
                    except OSError:
                        return
                    finally:
                        try:
                            dst.setblocking(False)
                        except OSError:
                            pass
    finally:
        for s in (sock_a, sock_b):
            try:
                s.close()
            except OSError:
                pass


def _parse_loopback_proxy_target(proxy_url: str, *, default_port: int) -> tuple[str, int]:
    parts = urlsplit(proxy_url.strip())
    host = parts.hostname or ""
    if host not in _LOOPBACK_HOSTS:
        raise ScopeDenied(
            f"Refusing non-loopback Clash proxy bridge target {host!r}",
            details={"reason": "proxy_required"},
        )
    port = int(parts.port or default_port)
    return ("127.0.0.1" if host == "localhost" else host), port


class _ThreadingUnixProxyServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class _ClashProxyBridge:
    """Host-netns Unix-socket forwarder exposing ONLY loopback Clash HTTP/SOCKS5 endpoints into a private netns.

    Enforces SO_PEERCRED seat authorization on every connection, connects on-demand to Clash (so pure
    offline commands still work when Clash is temporarily offline, while outbound requests fail closed
    without ever falling back to direct internet), and actively terminates tracked connections on close().
    """

    def __init__(
        self,
        sock_dir: Path,
        base_name: str,
        *,
        http_target: tuple[str, int],
        socks_target: tuple[str, int] | None = None,
        expected_ids: tuple[int, int] | None = None,
        allowed_root_pid_fn=None,
    ) -> None:
        self.http_target = http_target
        self.socks_target = socks_target
        self.expected_ids = expected_ids
        self._allowed_root_pid_fn = allowed_root_pid_fn
        self.http_sock_path = sock_dir / f"{base_name}-http.sock"
        self.socks_sock_path = (sock_dir / f"{base_name}-socks.sock") if socks_target is not None else None
        self._servers: list[tuple[socketserver.UnixStreamServer, Path]] = []
        self._active_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()
        self._stop_event = threading.Event()
        try:
            self._start_listener(self.http_sock_path, http_target)
            if self.socks_sock_path is not None and socks_target is not None:
                self._start_listener(self.socks_sock_path, socks_target)
        except Exception:
            self.close()
            raise

    def _start_listener(self, sock_path: Path, target: tuple[str, int]) -> None:
        if sock_path.exists():
            sock_path.unlink()
        bridge = self

        class _ForwardHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                root_pid = bridge._allowed_root_pid_fn() if callable(bridge._allowed_root_pid_fn) else None
                if bridge._stop_event.is_set() or not _peer_authorized(
                    self.request, bridge.expected_ids, allowed_root_pid=root_pid,
                ):
                    try:
                        self.request.close()
                    except OSError:
                        pass
                    return
                try:
                    upstream = socket.create_connection(target, timeout=10.0)
                except OSError:
                    try:
                        self.request.close()
                    except OSError:
                        pass
                    return
                with bridge._active_lock:
                    bridge._active_sockets.add(self.request)
                    bridge._active_sockets.add(upstream)
                try:
                    _relay_stream_sockets(self.request, upstream, stop_event=bridge._stop_event)
                finally:
                    with bridge._active_lock:
                        bridge._active_sockets.discard(self.request)
                        bridge._active_sockets.discard(upstream)

        srv = _ThreadingUnixProxyServer(str(sock_path), _ForwardHandler)
        os.chmod(sock_path, 0o600)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        self._servers.append((srv, sock_path))

    @property
    def socket_paths(self) -> list[Path]:
        return [p for _, p in self._servers]

    def close(self) -> None:
        self._stop_event.set()
        with self._active_lock:
            live = list(self._active_sockets)
            self._active_sockets.clear()
        for s in live:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        for srv, sp in self._servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            try:
                sp.unlink(missing_ok=True)
            except OSError:
                pass
        self._servers.clear()


def _pick_netns_python(*, unprivileged: bool) -> str:
    """Select a Python 3 interpreter reachable by the unprivileged seat UID for private netns bootstrap."""
    candidates: list[str] = []
    cur = str(Path(sys.executable).resolve())
    if not unprivileged or _is_world_traversable(Path(cur).parent):
        candidates.append(cur)
    for p in ("/opt/conda/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"):
        if p not in candidates and Path(p).is_file():
            candidates.append(p)
    found = shutil.which("python3")
    if found and found not in candidates:
        candidates.append(found)
    for cand in candidates:
        cp = Path(cand)
        if cp.is_file() and (not unprivileged or _is_world_traversable(cp.parent)):
            return str(cp)
    raise ScopeDenied(
        "No unprivileged-accessible python3 interpreter available for Clash netns isolation",
        details={"reason": "workstation_isolation_unavailable"},
    )


def _sanitized_workstation_env(
    root_dir: Path,
    *,
    run_id: str,
    blind: bool = False,
    socket_path: Path | None = None,
    check_proxy: bool = False,
    unprivileged: bool = False,
) -> dict[str, str]:
    """Build a strictly isolated child environment (ZERO host credentials, ZERO host HOME, forced Clash or offline)."""
    home_dir = root_dir / "home"
    tmp_dir = root_dir / "tmp"
    bin_dir = root_dir / "bin"
    pylib_dir = root_dir / "pylib"
    for d in (home_dir, tmp_dir, bin_dir, pylib_dir):
        d.mkdir(parents=True, exist_ok=True)

    path_entries = [str(bin_dir)]
    python_bin = Path(sys.executable).resolve().parent
    if not unprivileged or _is_world_traversable(python_bin):
        path_entries.append(str(python_bin))
    for sys_bin in ("/opt/conda/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if Path(sys_bin).is_dir():
            path_entries.append(sys_bin)
    base_path = ":".join(dict.fromkeys(path_entries))
    env: dict[str, str] = {
        "PATH": base_path,
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(pylib_dir),
        "GX_RUN_ID": run_id,
        "GX_WORKSPACE_ROOT": str(root_dir),
        "GX_WORK_DIR": str(root_dir / "work"),
        "GX_OBJECTS_DIR": str(root_dir / "objects"),
        "GX_INDEX_PATH": str(root_dir / "index.jsonl"),
        "GX_BLIND_SEAT": "1" if blind else "0",
    }
    if not blind:
        env["GX_RUNS_DIR"] = str(root_dir / "runs")
    if socket_path is not None:
        env["GX_WORKSTATION_SOCKET"] = str(socket_path)

    if blind:
        # Strict offline blind seat: zero external proxy, unroutable sentinel prevents accidental egress.
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[k] = "http://127.0.0.1:1"
        env["NO_PROXY"] = ""
        env["no_proxy"] = ""
    else:
        proxy_map = profiles.proxy_settings()
        if check_proxy:
            profiles.clash_env(check=True)
        env.update(proxy_map)
    return env


def _install_client_shims(root_dir: Path) -> None:
    """Install thin `gx.py` SDK and `bin/gx` CLI inside the workstation (zero DB or host credential access)."""
    pylib_dir = root_dir / "pylib"
    bin_dir = root_dir / "bin"
    pylib_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    sdk_src = '''"""Thin GX workstation client SDK (talks only to bound per-seat local Unix socket)."""
from __future__ import annotations
import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence


def _rpc(method: str, params: dict[str, Any] | None = None) -> Any:
    sock_path = os.environ.get("GX_WORKSTATION_SOCKET")
    if not sock_path:
        raise RuntimeError("GX_WORKSTATION_SOCKET is not set in this workstation environment")
    req = (json.dumps({"method": method, "params": params or {}}, separators=(",", ":")) + "\\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall(req)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
    resp = json.loads(b"".join(chunks).decode("utf-8"))
    if not resp.get("ok"):
        raise RuntimeError(f"GX RPC error ({resp.get('code', 'ERROR')}): {resp.get('error')}")
    return resp["result"]


def fetch(url: str, output: str | None = None) -> dict[str, Any]:
    return _rpc("fetch", {"url": url, "output": output})


def objects(object_type: str | None = None, include_other_runs: bool = True) -> list[dict[str, Any]]:
    return _rpc("objects", {"object_type": object_type, "include_other_runs": include_other_runs})


def methods(query: str | None = None, limit: int = 50, *, offset: int = 0, all_versions: bool = False) -> list[dict[str, Any]]:
    return _rpc("methods", {"query": query, "limit": limit, "offset": offset, "all_versions": bool(all_versions)})


def seal(path: str, *, kind: str = "workspace_output", object_type: str | None = None, inputs: Sequence[str] = ()) -> dict[str, Any]:
    return _rpc("seal", {"path": str(path), "kind": kind, "object_type": object_type, "inputs": list(inputs)})


def submit(capability: str, inputs: Mapping[str, Any] | Sequence[Any] | None = None, *, provider: str | None = None, params: Mapping[str, Any] | None = None, op_id: str | None = None, question: str | None = None) -> dict[str, Any]:
    return _rpc("submit_step", {"capability": capability, **({"provider": provider} if provider else {}), "inputs": inputs, "parameters": dict(params or {}), "op_id": op_id, "question": question, "wait": False})


def run(capability: str, inputs: Mapping[str, Any] | Sequence[Any] | None = None, *, provider: str | None = None, params: Mapping[str, Any] | None = None, op_id: str | None = None, question: str | None = None, wait: bool = True, timeout_s: float = 3600.0) -> dict[str, Any]:
    return _rpc("submit_step", {"capability": capability, **({"provider": provider} if provider else {}), "inputs": inputs, "parameters": dict(params or {}), "op_id": op_id, "question": question, "wait": bool(wait), "timeout_s": timeout_s})


def status(*, op_id: str | None = None, node_id: str | None = None) -> dict[str, Any]:
    return _rpc("step_status", {"op_id": op_id, "node_id": node_id})


def step(cmd: Sequence[str] | str, *, inputs: Sequence[str] = (), outputs: Sequence[str] = (), cwd: str | None = None) -> list[dict[str, Any]]:
    proc = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=cwd or os.environ.get("GX_WORK_DIR"), check=True)
    _ = proc
    return [seal(out, inputs=inputs) for out in outputs]
'''
    cli_src = '''#!/usr/bin/env python3
import argparse, json, sys
import gx

def _parse_kv(items):
    out = {}
    for item in items or ():
        if "=" not in item:
            raise SystemExit(f"Expected key=value, got {item!r}")
        k, v = item.split("=", 1)
        try:
            out[k] = json.loads(v)
        except Exception:
            out[k] = v
    return out

def main():
    p = argparse.ArgumentParser(prog="gx")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("url")
    f.add_argument("-o", "--output", default=None)
    o = sub.add_parser("objects")
    o.add_argument("--type", dest="object_type", default=None)
    m = sub.add_parser("methods")
    m.add_argument("--query", default=None)
    m.add_argument("--limit", type=int, default=50)
    m.add_argument("--offset", type=int, default=0)
    m.add_argument("--all-versions", action="store_true")
    s = sub.add_parser("seal")
    s.add_argument("path")
    s.add_argument("--kind", default="workspace_output")
    s.add_argument("--object-type", default=None)
    r = sub.add_parser("run")
    r.add_argument("capability")
    r.add_argument("--provider", default=None)
    r.add_argument("--input", action="append", default=[])
    r.add_argument("--param", action="append", default=[])
    r.add_argument("--op-id", default=None)
    r.add_argument("--async", dest="async_mode", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--op-id", default=None)
    st.add_argument("--node-id", default=None)
    a = p.parse_args()
    if a.cmd == "fetch":
        res = gx.fetch(a.url, a.output)
    elif a.cmd == "objects":
        res = gx.objects(object_type=a.object_type)
    elif a.cmd == "methods":
        res = gx.methods(query=a.query, limit=a.limit, offset=a.offset, all_versions=a.all_versions)
    elif a.cmd == "seal":
        res = gx.seal(a.path, kind=a.kind, object_type=a.object_type)
    elif a.cmd == "run":
        inp = {}
        for item in a.input:
            k, v = item.split("=", 1)
            inp[k] = v
        res = gx.run(a.capability, inputs=inp, provider=a.provider, params=_parse_kv(a.param), op_id=a.op_id, wait=not a.async_mode)
    elif a.cmd == "status":
        res = gx.status(op_id=a.op_id, node_id=a.node_id)
    print(json.dumps(res, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()
'''
    netns_entry_src = '''"""In-netns Clash loopback bridge entrypoint (root-owned read-only shim, Phase 24 Batch 2).

Runs inside `unshare --user --net --map-root-user`:
1. Brings up private loopback `lo` (external routes remain absent -> direct non-Clash sockets get ENETUNREACH).
2. Exposes private 127.0.0.1 ephemeral HTTP/SOCKS5 forwarders tunneling ONLY to host-owned Clash Unix sockets.
3. Launches `/bin/bash -lc <command>` with HTTP_PROXY/HTTPS_PROXY/ALL_PROXY pointing to the private bridge.
"""
from __future__ import annotations
import fcntl
import os
import select
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading


def _bring_up_lo() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifreq = struct.pack("16sH14x", b"lo", 0)
        flags = struct.unpack("16sH14x", fcntl.ioctl(s.fileno(), 0x8913, ifreq))[1]
        fcntl.ioctl(s.fileno(), 0x8914, struct.pack("16sH14x", b"lo", flags | 0x1))
    finally:
        s.close()


def _relay(a: socket.socket, b: socket.socket) -> None:
    try:
        a.setblocking(False)
        b.setblocking(False)
        open_a = True
        open_b = True
        while open_a or open_b:
            rlist = ([a] if open_a else []) + ([b] if open_b else [])
            if not rlist:
                break
            try:
                readable, _, _ = select.select(rlist, [], [], 30.0)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            for src in readable:
                dst = b if src is a else a
                try:
                    chunk = src.recv(65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    if src is a:
                        open_a = False
                    else:
                        open_b = False
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                else:
                    dst.setblocking(True)
                    try:
                        dst.sendall(chunk)
                    except OSError:
                        return
                    finally:
                        try:
                            dst.setblocking(False)
                        except OSError:
                            pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


class _LocalTcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_forwarder(unix_sock: str) -> tuple[_LocalTcpServer, int]:
    class _H(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                up.connect(unix_sock)
            except OSError:
                try:
                    up.close()
                    self.request.close()
                except OSError:
                    pass
                return
            _relay(self.request, up)

    srv = _LocalTcpServer(("127.0.0.1", 0), _H)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, port


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("_gx_netns_entry: missing command argument\\n")
        return 2
    cmd = sys.argv[1]
    http_sock = os.environ.get("GX_CLASH_HTTP_SOCK")
    socks_sock = os.environ.get("GX_CLASH_SOCKS_SOCK")
    if not http_sock:
        sys.stderr.write("_gx_netns_entry: GX_CLASH_HTTP_SOCK required\\n")
        return 2

    _bring_up_lo()
    servers: list[_LocalTcpServer] = []
    http_srv, http_port = _start_forwarder(http_sock)
    servers.append(http_srv)
    socks_port = None
    if socks_sock:
        socks_srv, socks_port = _start_forwarder(socks_sock)
        servers.append(socks_srv)

    child_env = dict(os.environ)
    child_env.pop("GX_CLASH_HTTP_SOCK", None)
    child_env.pop("GX_CLASH_SOCKS_SOCK", None)
    http_url = f"http://127.0.0.1:{http_port}"
    child_env["HTTP_PROXY"] = http_url
    child_env["HTTPS_PROXY"] = http_url
    child_env["http_proxy"] = http_url
    child_env["https_proxy"] = http_url
    if socks_port is not None:
        socks_url = f"socks5h://127.0.0.1:{socks_port}"
        child_env["ALL_PROXY"] = socks_url
        child_env["all_proxy"] = socks_url
    else:
        child_env.pop("ALL_PROXY", None)
        child_env.pop("all_proxy", None)
    child_env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    child_env["no_proxy"] = "localhost,127.0.0.1,::1"
    child_env["PIP_ROOT_USER_ACTION"] = "ignore"

    proc = subprocess.Popen(["/bin/bash", "-lc", cmd], env=child_env)

    def _fwd(signum, _frame):
        try:
            proc.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _fwd)
    signal.signal(signal.SIGINT, _fwd)
    try:
        return int(proc.wait())
    finally:
        for srv in servers:
            try:
                srv.server_close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
'''
    workspace_objects._write_readonly_file(pylib_dir / "gx.py", sdk_src.encode("utf-8"), boundary=root_dir)
    workspace_objects._write_readonly_file(pylib_dir / "_gx_netns_entry.py", netns_entry_src.encode("utf-8"), boundary=root_dir)
    cli_path = bin_dir / "gx"
    workspace_objects._write_readonly_file(cli_path, cli_src.encode("utf-8"), boundary=root_dir)
    os.chmod(cli_path, 0o550)


def _open_via_mandatory_proxy(
    url: str,
    *,
    proxies: Mapping[str, str],
    timeout_s: float,
    max_bytes: int,
    max_redirects: int = 8,
) -> tuple[int, str, str | None, bytes, list[str]]:
    """HTTP/HTTPS fetch physically routed ONLY through Clash proxy sockets (100% immune to NO_PROXY bypass)."""
    current = url.strip()
    redirects: list[str] = []
    for _hop in range(max_redirects + 1):
        parsed = urlsplit(current)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise SchemaInvalid(f"fetch supports only http:// or https:// URLs (got {parsed.scheme!r})")
        if parsed.scheme not in proxies:
            raise ScopeDenied(
                f"Target scheme {parsed.scheme!r} lacks mandatory Clash proxy",
                details={"reason": "proxy_required"},
            )
        p_parts = urlsplit(proxies[parsed.scheme])
        if p_parts.scheme != "http" or not p_parts.hostname or not p_parts.port:
            raise ConnectionError(f"Invalid Clash HTTP proxy endpoint for scheme {parsed.scheme!r}")

        headers = {"User-Agent": "GX-Workstation/24", "Connection": "close"}
        if parsed.scheme == "http":
            conn = http.client.HTTPConnection(p_parts.hostname, p_parts.port, timeout=float(timeout_s))
            target_uri = current
            headers["Host"] = parsed.netloc
        else:
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(p_parts.hostname, p_parts.port, timeout=float(timeout_s), context=ctx)
            conn.set_tunnel(parsed.hostname, parsed.port or 443)
            target_uri = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")

        try:
            conn.request("GET", target_uri, headers=headers)
            resp = conn.getresponse()
            status_code = int(resp.status)
            if status_code in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if not loc:
                    raise SchemaInvalid(f"Redirect response ({status_code}) missing Location header")
                next_url = urljoin(current, loc)
                hop_scheme = urlsplit(next_url).scheme
                if hop_scheme not in ("http", "https") or hop_scheme not in proxies:
                    raise ScopeDenied(
                        f"Redirect target scheme {hop_scheme!r} lacks mandatory Clash proxy",
                        details={"reason": "proxy_required"},
                    )
                redirects.append(redact_url(next_url))
                current = next_url
                continue

            if status_code >= 400:
                raise HTTPFetchError(status_code, redact_url(current))

            raw_ct = resp.getheader("Content-Type")
            content_type = raw_ct.split(";", 1)[0].strip().lower() if raw_ct else None
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    raise SchemaInvalid(f"Fetched payload exceeds max_bytes ({max_bytes})")
                chunks.append(buf)
            return status_code, current, content_type, b"".join(chunks), redirects
        finally:
            conn.close()
    raise SchemaInvalid(f"Too many redirects (>{max_redirects}) fetching {redact_url(url)}")


def fetch_url(
    conn: sqlite3.Connection,
    run_id: str,
    url: str,
    *,
    root_dir: Path,
    actor: str = "workstation",
    output: str | None = None,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
    timeout_s: float = 60.0,
    max_bytes: int = 256 * 1024 * 1024,
    wrap_network_errors: bool = False,
) -> dict[str, Any]:
    """Stream-download `url` strictly through Clash proxy (fail-closed, NO_PROXY-immune) and auto-seal."""
    if blind:
        raise ScopeDenied(
            "Blind seat cannot access external network or fetch URLs",
            details={"reason": "blind_isolation_violation"},
        )
    if not isinstance(url, str) or not url.strip():
        raise SchemaInvalid("fetch requires a nonempty http(s) URL")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SchemaInvalid("fetch supports only http:// or https:// URLs")

    # Mandatory fail-closed Clash proxy check (NEVER bypass proxy, NEVER direct fallback).
    try:
        proxy_env = profiles.clash_env(check=True)
        proxies: dict[str, str] = {}
        if proxy_env.get("HTTP_PROXY"):
            proxies["http"] = proxy_env["HTTP_PROXY"]
        if proxy_env.get("HTTPS_PROXY"):
            proxies["https"] = proxy_env["HTTPS_PROXY"]
        if parsed.scheme not in proxies:
            raise ConnectionError(f"Clash proxy endpoint for scheme {parsed.scheme!r} is required for fetch")
    except (OSError, ConnectionError) as exc:
        if wrap_network_errors:
            raise _translate_network_fetch_error(exc, url, proxy_stage=True) from exc
        raise

    fetched_at = clock.now_iso()
    try:
        status_code, final_url, content_type, data, redirects = _open_via_mandatory_proxy(
            url.strip(), proxies=proxies, timeout_s=float(timeout_s), max_bytes=max_bytes,
        )
    except (OSError, http.client.HTTPException) as exc:
        if wrap_network_errors:
            raise _translate_network_fetch_error(exc, url, proxy_stage=False) from exc
        raise
    work_dir = root_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    if work_dir.is_symlink():
        raise ScopeDenied("Refusing to write into symlink work_dir", details={"reason": "artifact_not_authorized"})
    if output:
        dest = Path(output)
        if not dest.is_absolute():
            dest = (root_dir / dest) if str(dest).startswith("work/") else (work_dir / dest)
        dest = workspace_objects._ensure_within(dest, work_dir, label="work_dir")
    else:
        url_name = Path(urlsplit(final_url).path).name or "downloaded.bin"
        dest = work_dir / "raw" / workspace_objects._safe_filename(url_name, fallback="downloaded.bin")
    workspace_objects._assert_no_symlink_components(dest, work_dir)
    # 1. Publish the EXACT downloaded HTTP response bytes directly into immutable ArtifactService
    #    BEFORE writing the mutable workspace convenience copy (100% immune to concurrent write/reopen TOCTOU!).
    data_sha = hashlib.sha256(data).hexdigest()
    safe_name = workspace_objects._safe_filename(dest.name)
    fetch_meta = {
        "provenance_level": "recorded_fetch",
        "original_url": redact_url(url.strip()),
        "final_url": redact_url(final_url),
        "redirect_chain": redirects,
        "status_code": status_code,
        "fetched_at_utc": fetched_at,
        "bytes": len(data),
        "sha256": data_sha,
        "proxy_endpoint": redact_url(proxies[parsed.scheme]),
        "proxy_used": True,
    }
    rel_src = str(dest.resolve().relative_to(work_dir.resolve()))
    prov_doc = {"fetch": fetch_meta, "source_rel_path": rel_src}
    ev_origin = {
        "kind": "PRIMARY_ACQUIRED",
        "history_complete": True,
        "acquisition_kind": "recorded_fetch",
        "original_url": fetch_meta["original_url"],
        "final_url": fetch_meta["final_url"],
        "proxy_used": True,
        "response_sha256": data_sha,
    }
    ns = f"{run_id}/workspace/{uuid.uuid4().hex[:12]}"
    mt = content_type or workspace_objects.mimetypes.guess_type(dest.name)[0] or "application/octet-stream"
    svc = ArtifactService(conn)
    if conn.in_transaction:
        art = svc.publish_bytes(
            namespace=ns,
            rel_path=safe_name,
            kind="fetched_material",
            media_type=mt,
            data=data,
            run_id=run_id,
            actor=actor,
            origin="INGEST",
            provenance=prov_doc,
            evidence_origin=ev_origin,
        )
    else:
        with store.transaction(conn, transaction_owner="Workspace", operation="fetch_url", run_id=run_id):
            art = svc.publish_bytes(
                namespace=ns,
                rel_path=safe_name,
                kind="fetched_material",
                media_type=mt,
                data=data,
                run_id=run_id,
                actor=actor,
                origin="INGEST",
                provenance=prov_doc,
                evidence_origin=ev_origin,
            )
    if art.sha256 != data_sha:
        raise RuntimeError(f"Published fetch artifact sha256 {art.sha256} != downloaded sha256 {data_sha}")

    # 2. Write the workspace convenience copy to work/raw/ purely via dir_fd + O_NOFOLLOW.
    rel_parent = dest.parent.resolve().relative_to(work_dir.resolve())
    pfd = os.open(str(work_dir.resolve()), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel_parent.parts:
            try:
                os.mkdir(part, 0o755, dir_fd=pfd)
            except FileExistsError:
                pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
            os.close(pfd)
            pfd = nxt
        try:
            st_dest = os.lstat(dest.name, dir_fd=pfd)
            if stat.S_ISLNK(st_dest.st_mode):
                raise ScopeDenied(
                    "Refusing to write fetched payload through symlink",
                    details={"reason": "artifact_not_authorized"},
                )
        except FileNotFoundError:
            pass
        tmp_name = f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=pfd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_name, dest.name, src_dir_fd=pfd, dst_dir_fd=pfd)
        except Exception:
            try:
                os.unlink(tmp_name, dir_fd=pfd)
            except OSError:
                pass
            raise
    finally:
        os.close(pfd)

    workspace_objects.project_workspace_views(
        conn, run_id, root_dir, blind=blind, blind_refs=blind_refs,
    )
    from . import v62_sources
    rdesc = v62_sources.read_descriptor(safe_name, origin="INGEST")
    return {
        **fetch_meta,
        "artifact_ref": art.artifact_ref,
        "path": str(dest),
        "object_path": str(root_dir / "objects" / art.artifact_ref / workspace_objects.projected_payload_filename(safe_name)),
        "sha256": art.sha256,
        "bytes": len(data),
        "read_with": rdesc["read_with"],
        "source_registration_status": "recorded_fetch_readable",
    }


def _snapshot_tree_mtimes(directory: Path) -> dict[Path, tuple[int, int]]:
    snap: dict[Path, tuple[int, int]] = {}
    if not directory.is_dir():
        return snap
    for p in directory.rglob("*"):
        if p.is_file() and not p.name.startswith("."):
            try:
                st = p.stat()
                snap[p] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
    return snap


class WorkstationSession:
    """Isolated per-Run/per-Seat workstation with Unix-socket RPC bridge and auto-sealing."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        root_dir: Path,
        *,
        actor: str = "workstation",
        scope: str = "run",
        blind: bool = False,
        blind_refs: Sequence[str] = (),
        check_proxy: bool = True,
    ) -> None:
        self.conn = conn
        try:
            db_row = conn.execute("PRAGMA database_list").fetchone()
            self._db_path = db_row[2] if db_row and db_row[2] else None
        except Exception:
            self._db_path = None
        self.run_id = run_id
        self.root_dir = Path(root_dir).resolve()
        self.actor = actor
        self.scope = scope
        self.blind = bool(blind)
        self.blind_refs = tuple(blind_refs)
        self.check_proxy = check_proxy
        self._lock = threading.Lock()
        self._rpc_created_refs: list[str] = []
        self._server: socketserver.UnixStreamServer | None = None
        self._thread: threading.Thread | None = None
        self._socket_path: Path | None = None
        self._clash_bridge: _ClashProxyBridge | None = None
        self._acl_applied_gid: int | None = None
        self._seat_ids_cache: tuple[int, int] | None = None
        self._active_child_pid: int | None = None

        self.root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _install_client_shims(self.root_dir)
        self.refresh_views()

    @property
    def work_dir(self) -> Path:
        return self.root_dir / "work"

    def _apply_projection_acl(self, conn: sqlite3.Connection | None = None, *, skip_if_applied: bool = False) -> None:
        c = conn or self.conn
        unpriv_ids = _resolve_seat_ids(
            c, run_id=self.run_id, scope=self.scope, actor=self.actor, blind=self.blind,
        )
        self._seat_ids_cache = unpriv_ids
        if unpriv_ids is not None:
            if skip_if_applied and self._acl_applied_gid == unpriv_ids[1]:
                return
            _enforce_projection_acl(self.root_dir, unpriv_ids[1])
            self._acl_applied_gid = unpriv_ids[1]

    def refresh_views(self, conn: sqlite3.Connection | None = None, *, force: bool = False) -> dict[str, Any]:
        c = conn or self.conn
        info = workspace_objects.project_workspace_views(
            c, self.run_id, self.root_dir, blind=self.blind, blind_refs=self.blind_refs, force=force,
        )
        self._apply_projection_acl(c, skip_if_applied=bool(info.get("skipped_unchanged")))
        return info

    def start_bridge(self) -> Path:
        """Start the local per-seat Unix socket server bound to this session's identity with SO_PEERCRED."""
        if self._socket_path is not None:
            return self._socket_path
        expected_ids = _resolve_seat_ids(
            self.conn, run_id=self.run_id, scope=self.scope, actor=self.actor, blind=self.blind,
        )
        self._seat_ids_cache = expected_ids
        # Keep Unix socket path short (<100 chars on Linux).
        sock_dir = Path("/tmp") / f"gx-ws-{os.getuid()}"
        sock_mode = 0o711 if expected_ids is not None else 0o700
        sock_dir.mkdir(mode=sock_mode, parents=True, exist_ok=True)
        os.chmod(sock_dir, sock_mode)
        sock_name = hashlib.sha256(
            f"{self.run_id}:{self.scope}:{self.actor}:{self.root_dir}:{os.getpid()}".encode()
        ).hexdigest()[:16] + "-" + secrets.token_hex(4)
        sock_path = sock_dir / f"{sock_name}.sock"
        if sock_path.exists():
            sock_path.unlink()

        session = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if not _peer_authorized(self.connection, expected_ids, allowed_root_pid=session._active_child_pid):
                    return
                raw = self.rfile.readline(1024 * 1024)
                if not raw:
                    return
                try:
                    req = json.loads(raw.decode("utf-8"))
                    method = req.get("method")
                    params = req.get("params") or {}
                    result = session._dispatch_rpc(method, params)
                    reply = {"ok": True, "result": result}
                except Exception as exc:
                    reply = {"ok": False, "code": type(exc).__name__, "error": str(exc)}
                self.wfile.write((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))

        srv = socketserver.UnixStreamServer(str(sock_path), _Handler)
        os.chmod(sock_path, 0o600)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        self._server = srv
        self._thread = th
        self._socket_path = sock_path
        return sock_path

    def start_clash_bridge(self) -> _ClashProxyBridge:
        """Start the host-netns Unix-socket bridge forwarding ONLY to loopback Clash endpoints.

        Connects to Clash lazily on actual outbound requests so pure offline local scripts continue to
        execute inside the isolated netns even if Clash is temporarily unavailable, while any outbound
        network request fails closed without ever falling back to direct internet!
        """
        if self.blind:
            raise ScopeDenied(
                "Blind seat cannot open Clash proxy egress bridge",
                details={"reason": "blind_isolation_violation"},
            )
        proxy_env = profiles.proxy_settings()
        http_url = proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY")
        if not http_url:
            raise ConnectionError("Mandatory Clash HTTP/HTTPS proxy endpoint is not configured")
        http_target = _parse_loopback_proxy_target(http_url, default_port=7890)
        socks_url = proxy_env.get("ALL_PROXY")
        socks_target = _parse_loopback_proxy_target(socks_url, default_port=7891) if socks_url else None
        expected_ids = _resolve_seat_ids(
            self.conn, run_id=self.run_id, scope=self.scope, actor=self.actor, blind=self.blind,
        )
        self._seat_ids_cache = expected_ids
        if (
            self._clash_bridge is not None
            and self._clash_bridge.http_target == http_target
            and self._clash_bridge.socks_target == socks_target
            and self._clash_bridge.expected_ids == expected_ids
            and all(p.exists() for p in self._clash_bridge.socket_paths)
        ):
            return self._clash_bridge
        if self._clash_bridge is not None:
            self._clash_bridge.close()
            self._clash_bridge = None
        sock_dir = Path("/tmp") / f"gx-ws-{os.getuid()}"
        sock_mode = 0o711 if expected_ids is not None else 0o700
        sock_dir.mkdir(mode=sock_mode, parents=True, exist_ok=True)
        os.chmod(sock_dir, sock_mode)
        base_name = hashlib.sha256(
            f"clash:{self.run_id}:{self.scope}:{self.actor}:{self.root_dir}:{os.getpid()}".encode()
        ).hexdigest()[:14] + "-" + secrets.token_hex(4)
        self._clash_bridge = _ClashProxyBridge(
            sock_dir, base_name,
            http_target=http_target, socks_target=socks_target, expected_ids=expected_ids,
            allowed_root_pid_fn=lambda: self._active_child_pid,
        )
        return self._clash_bridge

    def close(self) -> None:
        if self._clash_bridge is not None:
            try:
                self._clash_bridge.close()
            except Exception:
                pass
            self._clash_bridge = None
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._socket_path is not None:
            try:
                self._socket_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._socket_path = None

    def _dispatch_rpc(self, method: str, params: dict[str, Any]) -> Any:
        from ..persistence import store

        with self._lock:
            rpc_conn = store.connect(self._db_path) if self._db_path else self.conn
            try:
                res = self._dispatch_rpc_with_conn(rpc_conn, method, params)
                if isinstance(res, dict):
                    if isinstance(res.get("artifact_ref"), str):
                        self._rpc_created_refs.append(res["artifact_ref"])
                    outs = res.get("outputs")
                    if isinstance(outs, dict):
                        for item in outs.values():
                            if isinstance(item, dict) and isinstance(item.get("artifact_ref"), str):
                                self._rpc_created_refs.append(item["artifact_ref"])
                return res
            finally:
                if rpc_conn is not self.conn:
                    rpc_conn.close()

    def _dispatch_rpc_with_conn(self, rpc_conn: sqlite3.Connection, method: str, params: dict[str, Any]) -> Any:
        if method == "fetch":
            res = fetch_url(
                rpc_conn,
                self.run_id,
                params["url"],
                root_dir=self.root_dir,
                actor=self.actor,
                output=params.get("output"),
                blind=self.blind,
                blind_refs=self.blind_refs,
            )
            self._apply_projection_acl(rpc_conn)
            return res
        if method == "objects":
            ot = params.get("object_type")
            inc_other = bool(params.get("include_other_runs", True)) and not self.blind
            items = workspace_objects.shared_run_objects(
                rpc_conn,
                self.run_id,
                include_retracted=False,
                allowed_refs=list(self.blind_refs) if self.blind else None,
            )
            if inc_other:
                for other_rid in workspace_objects.project_run_ids(rpc_conn, self.run_id)[1:]:
                    items.extend(workspace_objects.shared_run_objects(rpc_conn, other_rid, include_retracted=False))
            if ot:
                items = [i for i in items if i.get("object_type") == ot]
            return items
        if method == "methods":
            return workspace_steps.list_site_methods(
                query=params.get("query"),
                limit=int(params.get("limit", 50)),
                offset=int(params.get("offset", 0)),
                all_versions=bool(params.get("all_versions", False)),
                conn=rpc_conn,
                run_id=self.run_id,
            )
        if method == "seal":
            p = Path(params["path"])
            if not p.is_absolute():
                p = (self.root_dir / p) if str(p).startswith("work/") else (self.work_dir / p)
            allowed_pb = workspace_objects.private_branch_for_scope(rpc_conn, self.run_id, self.scope)
            edges = []
            for idx, raw_in in enumerate(params.get("inputs") or ()):
                src_ref, _ = workspace_objects.resolve_ref_or_path(
                    rpc_conn, self.run_id, str(raw_in), actor=self.actor,
                    root_dir=self.root_dir, blind=self.blind, blind_refs=self.blind_refs,
                    allowed_private_branch=allowed_pb,
                )
                edges.append({"relation": "script_input", "ordinal": idx, "src_run": self.run_id, "src_ref": src_ref})
            art = workspace_objects.seal_file(
                rpc_conn,
                self.run_id,
                p,
                actor=self.actor,
                work_root=self.work_dir,
                kind=str(params.get("kind") or "workspace_output"),
                object_type=params.get("object_type"),
                edges=edges,
            )
            self.refresh_views(conn=rpc_conn)
            safe = workspace_objects.projected_payload_filename(p.name)
            return {
                "artifact_ref": art.artifact_ref,
                "sha256": art.sha256,
                "path": str(p),
                "object_path": str(self.root_dir / "objects" / art.artifact_ref / safe),
            }
        if method == "submit_step":
            res = workspace_steps.submit_step(
                rpc_conn,
                self.run_id,
                capability=params["capability"],
                provider=params.get("provider"),
                inputs=params.get("inputs"),
                parameters=params.get("parameters"),
                op_id=params.get("op_id"),
                question=params.get("question"),
                actor=self.actor,
                scope=self.scope,
                root_dir=self.root_dir,
                blind=self.blind,
                blind_refs=self.blind_refs,
                wait=bool(params.get("wait", False)),
                timeout_s=float(params.get("timeout_s", 3600.0)),
            )
            self._apply_projection_acl(rpc_conn)
            return res
        if method == "step_status":
            res = workspace_steps.step_status(
                rpc_conn,
                self.run_id,
                op_id=params.get("op_id"),
                node_id=params.get("node_id"),
                root_dir=self.root_dir,
                actor=self.actor,
                blind=self.blind,
                blind_refs=self.blind_refs,
            )
            self._apply_projection_acl(rpc_conn)
            return res
        raise SchemaInvalid(f"Unknown workstation RPC method {method!r}")

    def exec_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_s: float = _DEFAULT_EXEC_TIMEOUT_S,
        seal_outputs: Sequence[str] = (),
        input_refs: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Run an arbitrary command inside the isolated workstation and auto-seal outputs under `work/out/`."""
        if not isinstance(command, str) or not command.strip():
            raise SchemaInvalid("command must be a nonempty string")
        eff_timeout = max(1.0, min(float(timeout_s), float(_MAX_EXEC_TIMEOUT_S)))

        run_cwd = self.work_dir
        if cwd:
            cand = Path(cwd)
            if not cand.is_absolute():
                cand = (self.root_dir / cand) if str(cand).startswith("work/") else (self.work_dir / cand)
            run_cwd = workspace_objects._ensure_within(cand, self.work_dir, label="work_dir")
            run_cwd.mkdir(parents=True, exist_ok=True)

        # Ensure bridge socket (and Clash egress Unix bridge for ordinary seats) is up before spawning child!
        sock_path = self.start_bridge()
        clash_bridge = None if self.blind else self.start_clash_bridge()
        extra_socks = clash_bridge.socket_paths if clash_bridge is not None else ()
        unpriv_ids = _resolve_seat_ids(
            self.conn,
            run_id=self.run_id, scope=self.scope, actor=self.actor, blind=self.blind,
        )
        use_unpriv = _enforce_workstation_permissions(
            self.root_dir,
            db_path=self._db_path,
            socket_path=sock_path,
            extra_sockets=extra_socks,
            unpriv_ids=unpriv_ids,
        )
        env = _sanitized_workstation_env(
            self.root_dir,
            run_id=self.run_id,
            blind=self.blind,
            socket_path=sock_path,
            check_proxy=False,
            unprivileged=use_unpriv,
        )
        if clash_bridge is not None:
            env["GX_CLASH_HTTP_SOCK"] = str(clash_bridge.http_sock_path)
            if clash_bridge.socks_sock_path is not None:
                env["GX_CLASH_SOCKS_SOCK"] = str(clash_bridge.socks_sock_path)
        out_dir = self.work_dir / "out"
        before_out = _snapshot_tree_mtimes(out_dir)
        with self._lock:
            self._rpc_created_refs.clear()

        popen_kwargs: dict[str, Any] = {
            "cwd": str(run_cwd),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "start_new_session": True,
        }
        unshare_bin = shutil.which("unshare")
        if use_unpriv and unpriv_ids is not None:
            popen_kwargs["user"] = unpriv_ids[0]
            popen_kwargs["group"] = unpriv_ids[1]
            popen_kwargs["extra_groups"] = []
            if not unshare_bin:
                raise ScopeDenied(
                    "Workstation requires kernel network namespace isolation (`unshare` unavailable)",
                    details={"reason": "blind_isolation_violation" if self.blind else "workstation_isolation_unavailable"},
                )
            if self.blind:
                argv = [unshare_bin, "--user", "--net", "/bin/bash", "-lc", command]
                isolation_mode = "per_seat_uid_and_blind_netns"
            else:
                netns_py = _pick_netns_python(unprivileged=True)
                argv = [
                    unshare_bin, "--user", "--net", "--map-root-user",
                    netns_py, str(self.root_dir / "pylib" / "_gx_netns_entry.py"), command,
                ]
                isolation_mode = "per_seat_uid_and_clash_netns"
        elif os.geteuid() == 0 and os.environ.get("GX_WORKSTATION_ALLOW_ROOT_EXEC") != "1":
            raise ScopeDenied(
                "Refusing to execute arbitrary workstation command as root when unprivileged UID isolation is unavailable",
                details={"reason": "workstation_isolation_unavailable"},
            )
        elif self.blind:
            if not unshare_bin:
                raise ScopeDenied(
                    "Blind workstation requires kernel network namespace isolation (`unshare` unavailable)",
                    details={"reason": "blind_isolation_violation"},
                )
            argv = [unshare_bin, "--user", "--net", "/bin/bash", "-lc", command]
            isolation_mode = "non_root_blind_netns"
        else:
            if not unshare_bin:
                raise ScopeDenied(
                    "Workstation requires kernel Clash network namespace isolation (`unshare` unavailable)",
                    details={"reason": "workstation_isolation_unavailable"},
                )
            netns_py = _pick_netns_python(unprivileged=False)
            argv = [
                unshare_bin, "--user", "--net", "--map-root-user",
                netns_py, str(self.root_dir / "pylib" / "_gx_netns_entry.py"), command,
            ]
            isolation_mode = "non_root_clash_netns"

        t0 = time.monotonic()
        proc = subprocess.Popen(argv, **popen_kwargs)
        self._active_child_pid = proc.pid
        timed_out = False
        try:
            raw_out, raw_err = proc.communicate(timeout=eff_timeout)
            exit_code = int(proc.returncode)
            stdout = (raw_out or "")[:_MAX_OUTPUT_CHARS]
            stderr = (raw_err or "")[:_MAX_OUTPUT_CHARS]
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = -9
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            raw_out, raw_err = proc.communicate()
            stdout = (raw_out or "")[:_MAX_OUTPUT_CHARS]
            stderr = (raw_err or "")[:_MAX_OUTPUT_CHARS]
        finally:
            self._active_child_pid = None
            # Always reap/kill any lingering background descendant processes in this process group!
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        elapsed_s = round(time.monotonic() - t0, 3)

        # Build parent provenance edges from explicitly passed input_refs.
        allowed_pb = workspace_objects.private_branch_for_scope(self.conn, self.run_id, self.scope)
        edges: list[dict[str, Any]] = []
        for idx, raw_in in enumerate(input_refs or ()):
            src_ref, _ = workspace_objects.resolve_ref_or_path(
                self.conn, self.run_id, str(raw_in), actor=self.actor,
                root_dir=self.root_dir, blind=self.blind, blind_refs=self.blind_refs,
                allowed_private_branch=allowed_pb,
            )
            edges.append({"relation": "exec_input", "ordinal": idx, "src_run": self.run_id, "src_ref": src_ref})

        # Auto-seal newly created or modified files under work/out/ + any explicitly named seal_outputs.
        after_out = _snapshot_tree_mtimes(out_dir)
        to_seal: list[Path] = [
            p for p, stat_pair in sorted(after_out.items())
            if before_out.get(p) != stat_pair
        ]
        for raw_out in seal_outputs or ():
            p = Path(raw_out)
            if not p.is_absolute():
                p = (self.root_dir / p) if str(p).startswith("work/") else (self.work_dir / p)
            resolved = workspace_objects._ensure_within(p, self.work_dir, label="work_dir")
            if resolved.is_file() and resolved not in to_seal:
                to_seal.append(resolved)

        sealed: list[dict[str, Any]] = []
        cmd_sha = hashlib.sha256(command.encode("utf-8")).hexdigest()
        for out_path in to_seal:
            art = workspace_objects.seal_file(
                self.conn,
                self.run_id,
                out_path,
                actor=self.actor,
                work_root=self.work_dir,
                kind="workspace_output",
                origin="HOST_PUT",
                provenance={
                    "command_sha256": cmd_sha,
                    "exit_code": exit_code,
                    "executed_at_utc": clock.now_iso(),
                    "isolation_mode": isolation_mode,
                    "provenance_level": "recorded_exec",
                },
                edges=edges,
            )
            safe = workspace_objects.projected_payload_filename(out_path.name)
            sealed.append({
                "path": str(out_path),
                "artifact_ref": art.artifact_ref,
                "object_path": str(self.root_dir / "objects" / art.artifact_ref / safe),
                "sha256": art.sha256,
            })
        if sealed:
            self.refresh_views()
        with self._lock:
            rpc_refs = list(dict.fromkeys(self._rpc_created_refs))
            self._rpc_created_refs.clear()
        return {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "elapsed_s": elapsed_s,
            "isolation_mode": isolation_mode,
            "cwd": str(run_cwd),
            "stdout": stdout,
            "stderr": stderr,
            "sealed_outputs": sealed,
            "rpc_artifact_refs": rpc_refs,
            "work_dir": str(self.work_dir),
            "objects_dir": str(self.root_dir / "objects"),
            "runs_dir": None if self.blind else str(self.root_dir / "runs"),
            "index_path": str(self.root_dir / "index.jsonl"),
        }


def workstation_dir_for_run(conn: sqlite3.Connection, run_id: str, *, blind: bool = False, seat_tag: str = "shared") -> Path:
    """Deterministic persistent workstation directory uniquely scoped to `(db_identity, run_id, tag)`.

    Hashes the exact resolved DB file path (never just its parent dir) so two DBs sharing a parent
    directory and Run ID NEVER share a workstation directory. Mounts under
    `/var/tmp/gx-workstations/<db_hash>/<run_id>/<tag>` when `state/` sits under a `0700` parent.
    """
    db_path = conn.execute("PRAGMA database_list").fetchone()
    tag = f"blind-{seat_tag}" if blind else "shared"
    db_hash = hashlib.sha256(_db_identity(conn).encode("utf-8")).hexdigest()[:16]
    if db_path and db_path[2]:
        state_root = Path(db_path[2]).resolve().parent
        if os.geteuid() == 0 and os.environ.get("GX_WORKSTATION_ALLOW_ROOT_EXEC") != "1":
            if not str(state_root).startswith("/tmp/") and not _is_world_traversable(state_root):
                base = Path("/var/tmp/gx-workstations")
                base.mkdir(mode=0o711, parents=True, exist_ok=True)
                os.chmod(base, 0o711)
                return base / db_hash / run_id / tag
        return state_root / "workstations" / db_hash / run_id / tag
    base = Path("/var/tmp/gx-workstations") / f"uid-{os.getuid()}" / db_hash
    base.mkdir(mode=0o711, parents=True, exist_ok=True)
    return base / run_id / tag


def exec_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": EXEC_TOOL,
        "description": (
            "Run any shell, Python, Bash, or custom workflow command inside this Run's isolated research "
            "workstation (full multi-file coding, package installs, plotting, Clash-proxied downloads, and "
            "`gx fetch` / `gx run` / `import gx` calls to all GX GPU/CPU plugins). Non-terminating: call as "
            "many times as needed in the same turn. Files written to work/out/ are auto-sealed into objects/."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["command"],
            "properties": {
                "command": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
                "timeout_s": {"type": "number", "minimum": 1, "maximum": _MAX_EXEC_TIMEOUT_S},
                "seal_outputs": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "input_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
            },
        },
    }


def fetch_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": FETCH_TOOL,
        "description": (
            "Download any public URL (PDB/mmCIF, FASTA, literature PDF, dataset, script) through Clash proxy "
            "into work/raw/ and automatically seal it as a provenance-tracked first-class artifact_ref usable "
            "by all plugins and code."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["url"],
            "properties": {
                "url": {"type": "string", "minLength": 1},
                "output": {"type": "string", "minLength": 1},
            },
        },
    }


def run_step_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": RUN_STEP_TOOL,
        "description": (
            "Submit any site-installed GX CPU/GPU plugin method without ending the current turn. Accepts "
            "artifact_refs, projected objects/ or runs/ paths, or work/ files (auto-snapshotted read-only). "
            "Inherits GX GPU scheduling, budget accounting, idempotent op_id replay, and crash recovery."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["capability"],
            "properties": {
                "capability": {"type": "string", "minLength": 1},
                "provider": {"type": "string", "minLength": 1},
                "inputs": {"type": "object"},
                "parameters": {"type": "object"},
                "op_id": {"type": "string", "minLength": 1},
                "question": {"type": "string", "minLength": 1},
                "wait": {"type": "boolean"},
                "timeout_s": {"type": "number", "minimum": 1, "maximum": 7200},
            },
        },
    }
