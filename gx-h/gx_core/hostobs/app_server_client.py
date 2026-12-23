"""Synchronous stdlib client for Codex App Server's JSONL stdio protocol.

No handshake, thread, turn, retry, model selection or authority is implicit.
Callers own those policies. Callbacks run synchronously and must return promptly;
they may send but must not perform nested reads. A timeout does not cancel work.
Only the subprocess created by ``StdioTransport`` is signalled during cleanup.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import errno
import json
import math
import os
import selectors
import signal
import subprocess
import threading
import time
from typing import Any, Protocol


# A GX handler returns this only after a terminal dynamic call is committed.
# Codex then cancels its pending request as part of the exact Turn's interrupt.
# A normal None is still a JSON null response.
NO_TOOL_RESPONSE = object()


class AppServerError(Exception):
    """Base protocol/transport error; never a business outcome or retry grant."""

    cleanup_error: AppServerCleanupError | None = None
    io_stage: str | None = None


class AppServerCleanupError(AppServerError):
    """Owned resources remain uncertain; a subsequent close may retry reaping."""


class AppServerTimeout(AppServerError, TimeoutError):
    def __init__(self, message: str, *, request_id: int | None = None,
                 pending_ids: tuple[int, ...] = ()):
        super().__init__(message)
        self.request_id = request_id
        self.pending_ids = pending_ids
        self.rpc_method: str | None = None
        self.timeout_stage: str | None = None


class AppServerToolTimeout(AppServerTimeout):
    """The local synchronous handler exceeded its processing window; its business outcome must be reconciled."""


class AppServerDisconnected(AppServerError):
    def __init__(self, message: str, *, pending_ids: tuple[int, ...] = ()):
        super().__init__(message)
        self.pending_ids = pending_ids


class AppServerProtocolError(AppServerError):
    pending_ids: tuple[int, ...] = ()


class AppServerTruncatedFrame(AppServerProtocolError):
    """EOF left bytes without a terminating LF, even if they look like JSON."""


PURE_READ_RPC_METHODS = frozenset({
    "thread/read",
    "thread/turns/list",
    "thread/items/list",
    "thread/goal/get",
    "account/rateLimits/read",
})


def is_live_read_timeout(client, error):
    """True iff error is a read-stage timeout on a side-effect-free RPC whose transport is still open."""
    return (
        isinstance(error, AppServerTimeout)
        and not isinstance(error, AppServerToolTimeout)
        and error.timeout_stage == "read"
        and error.rpc_method in PURE_READ_RPC_METHODS
        and client is not None
        and not getattr(client, "is_closed", True)
    )


def is_pool_loss(client, error):
    """A wire fault can be quarantined only on the connection it closed."""
    if is_live_read_timeout(client, error):
        return False
    return isinstance(error, (AppServerDisconnected, AppServerTimeout)) or (
        isinstance(error, AppServerProtocolError) and error.io_stage == "read" and client.is_closed
    )


class AppServerFrameTooLarge(AppServerProtocolError):
    """The stdio transport cannot buffer a complete JSON line."""


class AppServerCallbackError(AppServerError):
    """Callback failure with arrival metadata only; never retain its frame/body."""

    def __init__(self, message: str, *, callback_method: str | None = None,
                 receive_seq: int | None = None, callback_kind: str | None = None,
                 stage: str | None = None):
        super().__init__(message)
        self.callback_method = callback_method
        self.receive_seq = receive_seq
        self.callback_kind = callback_kind
        self.stage = stage


@dataclass(frozen=True)
class ReceivedMessage:
    """A wire object plus local arrival order; callers must not mutate message."""

    receive_seq: int
    message: dict[str, Any]


class AppServerDeliveryPaused(AppServerError):
    """Yield to the caller without closing, cancelling or resending a request."""

    def __init__(self, received: ReceivedMessage, *, pending_ids: tuple[int, ...] = ()):
        super().__init__("App Server callback delivery paused")
        self.received = received
        self.request_id = None
        self.pending_ids = pending_ids


class AppServerResponseError(AppServerError):
    def __init__(self, received: ReceivedMessage):
        error = received.message["error"]
        super().__init__(f"App Server error {error['code']}: {error['message']}")
        self.code = error["code"]
        self.message = error["message"]
        self.data = error.get("data")
        self.request_id = received.message["id"]
        self.received = received


class Transport(Protocol):
    """One complete line per operation, including its newline.

    timeout is a positive remaining duration, not a fresh per-chunk deadline.
    read_line raises AppServerDisconnected at EOF, AppServerTimeout on expiry.
    close must be idempotent and release only resources owned by this transport.
    The client takes ownership of an injected transport after start().
    """

    def write_line(self, line: bytes, timeout: float) -> None: ...
    def read_line(self, timeout: float) -> bytes: ...
    def close(self) -> None: ...


def _duration(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("timeout must be a positive finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("timeout must be a positive finite number") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError("timeout must be a positive finite number")
    return result


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AppServerTimeout("App Server operation timed out")
    return remaining


class StdioTransport:
    """Own one explicitly supplied command, with bounded nonblocking pipe IO.

    stderr is drained concurrently with pipe IO and retained only as a bounded
    byte tail. It is never parsed as protocol or printed. No shell is used, no
    environment variables are rewritten, and no existing process is attached.
    close terminates/reaps the direct child; it does not claim descendant custody.
    """

    def __init__(self, argv: Sequence[str], *, cwd: str | os.PathLike | None = None,
                 env: Mapping[str, str] | None = None,
                 max_message_bytes: int = 16 * 1024 * 1024,
                 stderr_limit: int = 64 * 1024, cleanup_timeout: float = 1.0):
        if isinstance(argv, (str, bytes)) or not argv or any(
                not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv):
            raise ValueError("argv must be a nonempty sequence of nonempty strings")
        if type(max_message_bytes) is not int or max_message_bytes < 2:
            raise ValueError("max_message_bytes must be an integer >= 2")
        if type(stderr_limit) is not int or stderr_limit < 0:
            raise ValueError("stderr_limit must be a nonnegative integer")
        self.max_message_bytes = max_message_bytes
        self.stderr_limit = stderr_limit
        self.cleanup_timeout = _duration(cleanup_timeout)
        self._stderr = bytearray()
        self._stdout = bytearray()
        self._stdout_scan_from = 0
        self._eof = False
        self._closed = False
        self._cleanup_complete = False
        self.cleanup_error: AppServerCleanupError | None = None
        self._selector = selectors.DefaultSelector()
        try:
            self.process = subprocess.Popen(list(argv), cwd=cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, close_fds=True, start_new_session=True)
            for stream, name in ((self.process.stdout, "stdout"), (self.process.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                self._selector.register(stream, selectors.EVENT_READ, name)
            os.set_blocking(self.process.stdin.fileno(), False)
        except BaseException as primary:
            try:
                self.close()
            except Exception as cleanup:
                primary.cleanup_error = cleanup
                primary.add_note("Owned App Server cleanup also failed")
            raise

    @property
    def stderr_tail(self) -> bytes:
        return bytes(self._stderr)

    @property
    def read_fds(self) -> tuple[int, ...]:
        """Expose readiness to a shared Driver. The transport still owns all pipe reads."""
        return tuple(key.fd for key in self._selector.get_map().values() if key.events & selectors.EVENT_READ)

    @property
    def has_buffered_stdout(self) -> bool:
        """True when already-read bytes wait in the transport's stdout buffer."""
        return bool(self._stdout)

    @property
    def cleanup_pending(self) -> bool:
        return self._closed and not self._cleanup_complete

    @property
    def frame_ready(self) -> bool:
        return self._eof or self._stdout.find(b"\n", self._stdout_scan_from) >= 0

    def _first_newline(self) -> int:
        # Bytes before this offset have already been searched, including on a
        # previous write or timed-out read. A complete frame includes its LF.
        index = self._stdout.find(b"\n", self._stdout_scan_from)
        self._stdout_scan_from = len(self._stdout) if index < 0 else index
        if self._stdout_scan_from >= self.max_message_bytes:
            raise AppServerFrameTooLarge(
                f"App Server message exceeded bound (>={self._stdout_scan_from} bytes, limit {self.max_message_bytes})"
            )
        return index

    def _io(self, deadline: float) -> bool:
        events = self._selector.select(_remaining(deadline))
        if not events:
            raise AppServerTimeout("App Server pipe IO timed out")
        writable = False
        for key, _ in events:
            if key.data == "stdin":
                writable = True
                continue
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                self._selector.unregister(key.fileobj)
                if key.data == "stdout":
                    self._eof = True
                continue
            if key.data == "stderr":
                if self.stderr_limit:
                    self._stderr.extend(chunk)
                    del self._stderr[:-self.stderr_limit]
            else:
                self._stdout.extend(chunk)
                # Writing while the server floods stdout must also stay bounded.
                if len(self._stdout) > self.max_message_bytes * 2:
                    raise AppServerProtocolError("App Server stdout buffer exceeded bound")
                self._first_newline()
        return writable

    def write_line(self, line: bytes, timeout: float) -> None:
        if self._closed:
            raise AppServerDisconnected("App Server transport is closed")
        deadline = time.monotonic() + _duration(timeout)
        stream = self.process.stdin
        self._selector.register(stream, selectors.EVENT_WRITE, "stdin")
        try:
            offset = 0
            while offset < len(line):
                _remaining(deadline)
                try:
                    written = os.write(stream.fileno(), memoryview(line)[offset:])
                except BlockingIOError:
                    self._io(deadline)
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EPIPE, errno.EBADF):
                        raise AppServerDisconnected("App Server stdin disconnected") from exc
                    raise
                if written <= 0:
                    raise AppServerDisconnected("App Server stdin disconnected")
                offset += written
        finally:
            self._selector.unregister(stream)

    def read_line(self, timeout: float) -> bytes:
        if self._closed:
            raise AppServerDisconnected("App Server transport is closed")
        deadline = time.monotonic() + _duration(timeout)
        while True:
            index = self._first_newline()
            if index >= 0:
                line = bytes(memoryview(self._stdout)[:index + 1])
                del self._stdout[:index + 1]
                self._stdout_scan_from = 0
                return line
            if self._eof:
                if self._stdout:
                    raise AppServerTruncatedFrame("App Server disconnected with a partial JSON line")
                raise AppServerDisconnected("App Server stdout disconnected")
            self._io(deadline)

    def close(self) -> None:
        if self._cleanup_complete:
            return
        reap_only = self._closed
        self._closed = True
        proc = getattr(self, "process", None)
        failure = None
        try:
            if proc is not None:
                if reap_only:
                    # A previous bounded cleanup failed. Do not re-signal or
                    # discover another PID; wait only on the same owned Popen.
                    proc.wait(timeout=self.cleanup_timeout)
                elif proc.poll() is None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass  # It exited between poll and signal; still reap it.
                    try:
                        proc.wait(timeout=self.cleanup_timeout)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        proc.wait(timeout=self.cleanup_timeout)
                else:
                    proc.wait(timeout=self.cleanup_timeout)
        except Exception as exc:
            failure = exc
        finally:
            resources = [self._selector]
            if proc is not None:
                resources.extend((proc.stdin, proc.stdout, proc.stderr))
            for resource in resources:
                if resource is not None:
                    try:
                        resource.close()
                    except Exception as exc:
                        if failure is None:
                            failure = exc
        if failure is not None:
            self.cleanup_error = AppServerCleanupError("Owned App Server cleanup incomplete")
            raise self.cleanup_error from failure
        self._cleanup_complete = True
        self.cleanup_error = None


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("nonfinite JSON number")
    return value


def _valid_id(value: Any) -> bool:
    return type(value) in (int, str)


def _envelope(message: Any) -> None:
    if not isinstance(message, dict) or message.get("jsonrpc", "2.0") != "2.0":
        raise AppServerProtocolError("expected an App Server JSON object")
    if "method" in message:
        if not isinstance(message["method"], str) or not message["method"] or (
                "result" in message or "error" in message):
            raise AppServerProtocolError("invalid App Server request/notification")
        if "id" in message and not _valid_id(message["id"]):
            raise AppServerProtocolError("invalid App Server request id")
    else:
        if not _valid_id(message.get("id")) or ("result" in message) == ("error" in message):
            raise AppServerProtocolError("invalid App Server response")
        if "error" in message:
            error = message["error"]
            if not isinstance(error, dict) or type(error.get("code")) is not int or not isinstance(
                    error.get("message"), str):
                raise AppServerProtocolError("invalid App Server error response")


class AppServerClient:
    """Single-threaded request/response multiplexing with a retained event queue.

    Supply argv OR an already-open Transport, then call start (or use ``with``).
    A supplied env is forwarded exactly; inheriting env preserves proxy settings.
    Every received object has a per-client receive_seq starting at 1. Callbacks
    fire once on delivery (normally receipt; explicit pause may defer delivery).
    run_until consumes queued observations without replaying their callbacks.
    Requests use monotonically increasing integer ids in their own direction.
    Timeout leaves a pending read retryable with wait(the_same_id), never resends.
    A write failure closes the connection because a partial frame is ambiguous.
    max_message_bytes bounds outbound messages, incoming server requests and
    total deferred callback bytes. Set max_inbound_message_bytes to permit larger
    notifications and responses. Both frame limits include the terminating LF.
    """

    def __init__(self, argv: Sequence[str] | None = None, *,
                 cwd: str | os.PathLike | None = None, env: Mapping[str, str] | None = None,
                 transport: Transport | None = None,
                 on_notification: Callable[[ReceivedMessage], None] | None = None,
                 on_server_request: Callable[[ReceivedMessage], Any] | None = None,
                 retain_event: Callable[[ReceivedMessage], bool] | None = None,
                 default_timeout: float = 30.0, tool_processing_timeout: float = 300.0,
                 max_message_bytes: int = 16 * 1024 * 1024,
                 max_inbound_message_bytes: int | None = None,
                 max_pending: int = 256, max_events: int = 4096):
        if (argv is None) == (transport is None):
            raise ValueError("supply exactly one of argv or transport")
        if isinstance(argv, (str, bytes)):
            raise ValueError("argv must be a sequence of arguments, not a string")
        if max_inbound_message_bytes is None:
            max_inbound_message_bytes = max_message_bytes
        for name, value in (("max_pending", max_pending), ("max_events", max_events),
                            ("max_message_bytes", max_message_bytes),
                            ("max_inbound_message_bytes", max_inbound_message_bytes)):
            if type(value) is not int or value < 2:
                raise ValueError(f"{name} must be an integer >= 2")
        self.argv = tuple(argv) if argv is not None else None
        self.cwd, self.env = cwd, env
        self._transport = transport
        self.on_notification = on_notification
        self.on_server_request = on_server_request
        self._retain_event = retain_event
        self.default_timeout = _duration(default_timeout)
        self.tool_processing_timeout = _duration(tool_processing_timeout)
        self.max_message_bytes, self.max_pending, self.max_events = max_message_bytes, max_pending, max_events
        self.max_inbound_message_bytes = max_inbound_message_bytes
        self._started = self._closed = self._in_callback = False
        self._cleanup_complete = False
        self.cleanup_error: AppServerCleanupError | None = None
        self._next_id = 1
        self._pending: dict[int, str] = {}
        self._responses: dict[int, ReceivedMessage] = {}
        self._history: dict[int, ReceivedMessage] = {}
        self._retired: dict[int, None] = {}
        self._events: deque[ReceivedMessage] = deque()
        self._callbacks_paused = False
        self._deferred_events: deque[tuple[ReceivedMessage, int]] = deque()
        self._deferred_bytes = self._last_frame_bytes = 0
        self.last_received: ReceivedMessage | None = None
        self._receive_seq = 0

    @property
    def pending_ids(self) -> tuple[int, ...]:
        return tuple(sorted(self._pending))

    @property
    def transport(self) -> Transport | None:
        return self._transport

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def has_buffered_events(self) -> bool:
        return bool(self._events)

    @property
    def has_buffered_input(self) -> bool:
        return bool(getattr(self._transport, "has_buffered_stdout", False))

    def drain_events(self) -> int:
        """Discard already-delivered events waiting in the pull queue without replaying callbacks."""
        count = len(self._events)
        self._events.clear()
        return count

    def pump_once(self, *, timeout: float | None = None, poll_interval: float | None = None) -> bool:
        """Read and process at most one inbound frame; return False on poll_interval wakeup."""
        self._ready(reading=True)
        deadline = self._deadline(timeout)
        poll_at = self._deadline(poll_interval) if poll_interval is not None else None
        return self._pump(deadline, poll_at=poll_at)

    def pump_ready_once(self) -> bool:
        """Non-blockingly read and dispatch at most one already-ready inbound frame.

        Preserves callback pause, nested-callback exclusion, and disconnect propagation.
        """
        if self._closed or not self._started or self._callbacks_paused or self._in_callback or self._transport is None:
            return False
        transport = self._transport
        ready = False
        if isinstance(transport, StdioTransport):
            ready = bool(transport.frame_ready)
            if not ready and getattr(transport, "read_fds", ()):
                with selectors.DefaultSelector() as selector:
                    for fd in transport.read_fds:
                        selector.register(fd, selectors.EVENT_READ)
                    ready = bool(selector.select(0))
        else:
            ready = bool(self.has_buffered_input)
        if not ready:
            return False
        try:
            return bool(self.pump_once(timeout=None, poll_interval=0.001))
        except (AppServerTimeout, AppServerDeliveryPaused):
            return False

    def start(self) -> AppServerClient:
        if self._closed:
            raise AppServerDisconnected("App Server client is closed", pending_ids=self.pending_ids)
        if not self._started:
            if self._transport is None:
                self._transport = StdioTransport(self.argv, cwd=self.cwd, env=self.env,
                                                 max_message_bytes=self.max_inbound_message_bytes)
            self._started = True
        return self

    def __enter__(self) -> AppServerClient:
        return self.start()

    def __exit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        if exc is None:
            self.close()
        else:
            self._close_preserving(exc)

    def close(self) -> None:
        self._closed = True
        if self._cleanup_complete:
            return
        if self._started and self._transport is not None:
            try:
                self._transport.close()
            except AppServerCleanupError as exc:
                self.cleanup_error = exc
                raise
            except Exception as exc:
                self.cleanup_error = AppServerCleanupError("App Server transport cleanup incomplete")
                raise self.cleanup_error from exc
        self._cleanup_complete = True
        self.cleanup_error = None

    @property
    def cleanup_pending(self) -> bool:
        return self._closed and not self._cleanup_complete

    def _close_preserving(self, primary: BaseException) -> None:
        """Cleanup uncertainty must never replace the primary UNKNOWN error."""
        try:
            self.close()
        except Exception as cleanup:
            primary.cleanup_error = cleanup
            primary.add_note("App Server cleanup incomplete; close() may retry bounded reaping")

    def _ready(self, *, reading: bool = False) -> None:
        if not self._started or self._closed:
            raise AppServerDisconnected("App Server client is not open", pending_ids=self.pending_ids)
        if reading and self._in_callback:
            raise RuntimeError("nested App Server reads inside callbacks are unsupported")

    def _deadline(self, timeout: float | None) -> float:
        return time.monotonic() + _duration(self.default_timeout if timeout is None else timeout)

    def _write(self, message: dict[str, Any], deadline: float, *, callback_method=None) -> None:
        # Encode before entering transport: an invalid local object was never sent.
        try:
            line = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
        except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
            raise ValueError("outbound App Server message is not finite UTF-8 JSON") from exc
        if len(line) > self.max_message_bytes:
            raise ValueError("outbound App Server message exceeded bound")
        try:
            self._transport.write_line(line, _remaining(deadline))
        except AppServerError as exc:
            # Backpressure may drain stdout mid-write. The outgoing effect is unknown.
            exc.io_stage = "write"
            exc.pending_ids = self.pending_ids
            if isinstance(exc, AppServerTimeout):
                exc.rpc_method = message.get("method") or ("item/tool/call" if callback_method == "item/tool/call" else None)
                exc.timeout_stage = "write"
            self._close_preserving(exc)
            raise
        except (OSError, ValueError) as exc:
            # A transport error can follow a partial write. It must not look
            # like the local JSON encoding ValueError handled by _send.
            primary = AppServerDisconnected("App Server write failed", pending_ids=self.pending_ids)
            primary.io_stage = "write"
            self._close_preserving(primary)
            raise primary from exc
        except BaseException as exc:
            self._close_preserving(exc)
            raise

    @staticmethod
    def _method(method: str) -> None:
        if not isinstance(method, str) or not method:
            raise ValueError("method must be a nonempty string")

    def _send(self, method: str, params: Any, deadline: float) -> int:
        self._ready()
        self._method(method)
        if len(self._pending) >= self.max_pending:
            raise AppServerProtocolError("too many outstanding App Server requests")
        request_id = self._next_id
        self._next_id += 1
        self._pending[request_id] = method
        try:
            self._write({"id": request_id, "method": method, "params": {} if params is None else params}, deadline)
        except ValueError:
            del self._pending[request_id]
            raise
        except AppServerError as exc:
            exc.request_id = request_id
            exc.pending_ids = self.pending_ids
            raise
        return request_id

    def send(self, method: str, params: Any = None, *, timeout: float | None = None) -> int:
        """Send once and retain the id for a subsequent wait; never retry."""
        try:
            return self._send(method, params, self._deadline(timeout))
        except AppServerTimeout as exc:
            exc.pending_ids = self.pending_ids
            raise

    def notify(self, method: str, params: Any = None, *, timeout: float | None = None) -> None:
        self._ready()
        self._method(method)
        self._write({"method": method, "params": {} if params is None else params}, self._deadline(timeout))

    def response_received(self, request_id: int) -> ReceivedMessage | None:
        """Return an outstanding reply's arrival metadata or a recently consumed reply."""
        return self._responses.get(request_id) or self._history.get(request_id)

    def retire(self, request_id: int) -> bool:
        """Release a request after its owner has independently reconciled its effects.

        No frame is sent. An outstanding reply already read is consumed immediately.
        For a missing reply, retain its exact ID to absorb one eventual response.
        At most max_events missing replies are remembered. A still later unmatched
        frame closes the connection under the usual unsolicited-response rule.
        """
        self._ready()
        if type(request_id) is not int or request_id not in self._pending:
            return False
        del self._pending[request_id]
        if self._responses.pop(request_id, None) is None:
            self._retired[request_id] = None
            if len(self._retired) > self.max_events:
                del self._retired[next(iter(self._retired))]
        return True

    @property
    def callbacks_paused(self) -> bool:
        return self._callbacks_paused

    def pause_callbacks(self) -> None:
        """Finish the current callback, then yield and defer later callbacks.

        The current event is not replayed; its caller owns any staged facts.
        Explicit outer requests still receive responses while delivery is paused.
        No method, metadata lookup or server reply is automatically generated.
        """
        self._ready()
        self._callbacks_paused = True

    def resume_callbacks(self, *, timeout: float | None = None) -> None:
        """Deliver only already buffered events, once, in original wire order.

        Never reads the pipe or changes receive_seq/last_received. Deferred events
        are bounded by max_events and total original JSONL max_message_bytes.
        Business admission and the meaning of later response metadata are caller
        policy. An event handler may pause again; the remaining buffer stays put.
        """
        self._ready(reading=True)
        deadline = self._deadline(timeout)
        self._callbacks_paused = False
        try:
            while self._deferred_events:
                _remaining(deadline)
                received, size = self._deferred_events.popleft()
                self._deferred_bytes -= size
                self._deliver_callback(received, deadline)
                _remaining(deadline)
        except AppServerTimeout as exc:
            self._callbacks_paused = True
            exc.pending_ids = self.pending_ids
            raise

    def _receive(self, deadline: float) -> ReceivedMessage:
        try:
            line = self._transport.read_line(_remaining(deadline))
            if not isinstance(line, bytes) or not line.endswith(b"\n"):
                raise AppServerProtocolError("transport returned an incomplete JSON line")
            if len(line) > self.max_inbound_message_bytes:
                raise AppServerFrameTooLarge(
                    f"App Server message exceeded bound ({len(line)} > {self.max_inbound_message_bytes} bytes)"
                )
            try:
                message = json.loads(line.decode("utf-8"), object_pairs_hook=_pairs,
                    parse_float=_finite_float, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise AppServerProtocolError("invalid App Server UTF-8 JSON") from exc
            _envelope(message)
            if len(line) > self.max_message_bytes and "method" in message and "id" in message:
                raise AppServerProtocolError("incoming App Server request exceeded bound")
            self._last_frame_bytes = len(line)
            self._receive_seq += 1
            received = ReceivedMessage(self._receive_seq, message)
            self.last_received = received
            return received
        except AppServerTimeout as exc:
            exc.timeout_stage = "read"
            exc.pending_ids = self.pending_ids
            raise
        except BaseException as exc:
            if isinstance(exc, (AppServerDisconnected, AppServerProtocolError)):
                exc.io_stage = "read"
                exc.pending_ids = self.pending_ids
            if isinstance(exc, AppServerFrameTooLarge):
                # The same transport also drains stdout while writing. Only a
                # rejection here precedes dispatch and has no ambiguous write.
                exc.failure_code = "INBOUND_FRAME_LIMIT_BEFORE_DISPATCH"
            self._close_preserving(exc)
            raise

    def _pump(self, deadline: float, *, poll_at: float | None = None) -> bool:
        # The optional wakeup bounds the read only. A callback arriving just
        # before it still has the caller's full deadline to return its result.
        read_deadline = deadline if poll_at is None else min(deadline, poll_at)
        try:
            received = self._receive(read_deadline)
        except AppServerTimeout:
            if read_deadline == deadline:
                raise
            return False
        message = received.message
        if "method" not in message:
            request_id = message["id"]
            # str and int ids are distinct; bool was rejected by _envelope.
            if type(request_id) is int and request_id in self._retired:
                del self._retired[request_id]
            elif type(request_id) is int and request_id in self._pending and request_id not in self._responses:
                self._responses[request_id] = received
            else:
                primary = AppServerProtocolError("unsolicited or duplicate App Server response")
                primary.io_stage = "read"
                primary.pending_ids = self.pending_ids
                self._close_preserving(primary)
                raise primary
            self._history[request_id] = received
            if len(self._history) > self.max_pending:
                del self._history[next(iter(self._history))]
            return True
        keep = self._retain_event is None or self._retain_event(received)
        if keep:
            if len(self._events) >= self.max_events:
                primary = AppServerProtocolError("App Server event queue exceeded bound")
                self._close_preserving(primary)
                raise primary
            self._events.append(received)
        if self._callbacks_paused:
            if (len(self._deferred_events) >= self.max_events or
                    self._deferred_bytes + self._last_frame_bytes > self.max_message_bytes):
                primary = AppServerProtocolError("deferred callback buffer exceeded bound")
                self._close_preserving(primary)
                raise primary
            self._deferred_events.append((received, self._last_frame_bytes))
            self._deferred_bytes += self._last_frame_bytes
            return True
        self._deliver_callback(received, deadline)
        return True

    def _process_tool(self, callback, received):
        # GX drives its stdio client on the main thread, sharing the callback's SQLite
        # connection. Interrupt locally so active store transactions can roll back.
        # An embedding that already owns the process alarm retains it.
        deadline = self._deadline(self.tool_processing_timeout)

        def expired(*_):
            raise AppServerToolTimeout("GX synchronous tool processing deadline exceeded",
                                       request_id=received.message["id"], pending_ids=self.pending_ids)

        own_alarm = (threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer")
                     and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0))
        if own_alarm:
            previous = signal.signal(signal.SIGALRM, expired)
        try:
            if own_alarm:
                signal.setitimer(signal.ITIMER_REAL, self.tool_processing_timeout)
            result = callback(received)
            if time.monotonic() >= deadline:
                expired()
            return result
        finally:
            if own_alarm:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)

    def _deliver_callback(self, received: ReceivedMessage, deadline: float) -> None:
        message = received.message
        callback = self.on_server_request if "id" in message else self.on_notification
        metadata = {"callback_method": message["method"], "receive_seq": received.receive_seq,
                    "callback_kind": "request" if "id" in message else "notification"}
        # Tool handlers may commit a Job while the caller is polling for events.
        # Returning that result is a new, bounded write on the same connection.
        def reply_deadline():
            return self._deadline(None) if message["method"] == "item/tool/call" else deadline

        result = None
        try:
            self._in_callback = True
            if callback is not None:
                if "id" in message and message["method"] == "item/tool/call":
                    result = self._process_tool(callback, received)
                else:
                    result = callback(received)
        except AppServerToolTimeout as exc:
            exc.rpc_method = "item/tool/call"
            exc.timeout_stage = "processing"
            # A committed operation may already exist. The owner reconciles its
            # durable journal and the native turn before deciding whether to retry.
            self._close_preserving(exc)
            raise
        except Exception as exc:
            primary = AppServerCallbackError("App Server callback failed", **metadata, stage="handler")
            if "id" in message:
                try:
                    self._write({"id": message["id"], "error": {"code": -32603,
                        "message": "Client callback failed"}}, reply_deadline(), callback_method=message["method"])
                except Exception as reply_error:
                    # A failed error reply must not erase the original handler
                    # cause or imply that its business effects were undone.
                    primary.reply_error = reply_error
            self._close_preserving(primary)
            raise primary from exc
        finally:
            self._in_callback = False
        if ("id" in message and
                not (message["method"] == "item/tool/call" and result is NO_TOOL_RESPONSE)):
            response = {"id": message["id"], "result": result} if callback is not None else {
                "id": message["id"], "error": {"code": -32601, "message": "No client handler for server request"}}
            try:
                self._write(response, reply_deadline(), callback_method=message["method"])
            except ValueError as exc:
                primary = AppServerCallbackError("server callback returned invalid JSON",
                    **metadata, stage="result_encoding")
                self._close_preserving(primary)
                raise primary from exc
        if self._callbacks_paused:
            raise AppServerDeliveryPaused(received, pending_ids=self.pending_ids)

    def _pump_group(self, request_id, deadline, peers, on_peer_disconnect):
        """One frame per ready link. Keep this client's deadline, reader and response queue."""
        if not getattr(self.transport, "read_fds", ()):
            return self._pump(deadline)
        ready = set()
        with selectors.DefaultSelector() as selector:
            for client in (self, *peers):
                if client is not self and (client.is_closed or client.callbacks_paused
                        or len(client._events) >= client.max_events):
                    continue
                transport = client.transport
                if isinstance(transport, StdioTransport):
                    buffered = transport.frame_ready
                else:
                    buffered = client.has_buffered_input
                if buffered:
                    ready.add(client)
                for fd in getattr(transport, "read_fds", ()):
                    selector.register(fd, selectors.EVENT_READ, client)
            remaining = max(0., deadline - time.monotonic())
            ready.update(key.data for key, _ in selector.select(0 if ready else remaining))
        if time.monotonic() >= deadline:
            error = AppServerTimeout("App Server operation timed out")
            error.timeout_stage = "read"
            raise error
        # stderr and partial JSON may be readable before a complete line.
        # Bound that read, but retain the full deadline for a callback's reply.
        for client in (self, *peers):
            if client in ready:
                client._ready(reading=True)
                now = time.monotonic()
                if client is not self and deadline - now <= .001:
                    return self._pump(deadline)
                try:
                    client._pump(deadline, poll_at=now + .001)
                    if request_id in self._responses:
                        return
                except AppServerError as exc:
                    if client is not self:
                        exc.peer_failure = True
                        if on_peer_disconnect and is_pool_loss(client, exc):
                            # Only the owner can quarantine a failed peer. Never restart
                            # the in-flight RPC or give it a second deadline.
                            on_peer_disconnect(client, exc)
                            continue
                    raise

    def _wait(self, request_id: int, deadline: float, *, peers=(), on_peer_disconnect=None) -> Any:
        self._ready(reading=True)
        if type(request_id) is not int or request_id not in self._pending:
            raise ValueError("request_id is not outstanding on this client")
        try:
            while request_id not in self._responses:
                if peers:
                    self._pump_group(request_id, deadline, peers, on_peer_disconnect)
                else:
                    self._pump(deadline)
        except AppServerError as exc:
            if getattr(exc, "peer_failure", False):
                raise  # Preserve the failing link's own callback and request identifiers.
            if isinstance(exc, AppServerTimeout) and exc.timeout_stage == "read":
                exc.rpc_method = self._pending[request_id]
            exc.request_id = request_id
            exc.pending_ids = self.pending_ids
            raise
        received = self._responses.pop(request_id)
        del self._pending[request_id]
        if "error" in received.message:
            raise AppServerResponseError(received)
        return received.message["result"]

    def wait(self, request_id: int, *, timeout: float | None = None) -> Any:
        return self._wait(request_id, self._deadline(timeout))

    def request(self, method: str, params: Any = None, *, timeout: float | None = None,
                peers: Sequence[AppServerClient] = (),
                on_peer_disconnect: Callable[[AppServerClient, AppServerError], None] | None = None) -> Any:
        self._ready(reading=True)
        if peers and any(peer._in_callback for peer in peers):
            raise RuntimeError("nested App Server reads inside callbacks are unsupported")
        deadline = self._deadline(timeout)
        request_id = self._send(method, params, deadline)
        return self._wait(request_id, deadline, peers=peers, on_peer_disconnect=on_peer_disconnect)

    def run_until(self, predicate: Callable[[ReceivedMessage], bool], *,
                  timeout: float | None = None, poll_interval: float | None = None) -> ReceivedMessage | None:
        """Consume events in arrival order until predicate matches.

        Earlier nonmatching events are consumed, not silently retained forever.
        Responses are routed to wait(), not passed to the event predicate.
        With a poll interval, return None at the next wakeup, even on a quiet
        pipe. This leaves the connection, turn and pending requests untouched.
        """
        self._ready(reading=True)
        deadline = self._deadline(timeout)
        poll_at = self._deadline(poll_interval) if poll_interval is not None else None
        while True:
            while self._events:
                received = self._events.popleft()
                if predicate(received):
                    return received
            if not self._pump(deadline, poll_at=poll_at):
                return None
