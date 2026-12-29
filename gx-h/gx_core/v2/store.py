"""SQLite WAL event & transaction store for GX v2 Light-Kernel (zero p0 imports)."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterable, Mapping

from ..domain import clock, ids
from ..errors import IdempotencyConflict, LeaseExpired, LeaseHeld, SchemaInvalid, StaleRevision

SCHEMA_VERSION = "gx.v2/1"
_SCHEMA_SQL = Path(__file__).with_name("schema.sql")
_CONN_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=FULL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA recursive_triggers=ON;",
    "PRAGMA busy_timeout=15000;",
)


def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise SchemaInvalid(f"duplicate JSON key {key!r}", details={"field": key})
        out[key] = val
    return out


def _reject_non_finite(token: str) -> Any:
    raise SchemaInvalid(f"non-finite JSON constant {token!r}")


def _validate_json(value: Any, path: str = "$") -> None:
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaInvalid(f"non-finite number at {path}")
        return
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _validate_json(item, f"{path}[{i}]")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise SchemaInvalid(f"non-string JSON key at {path}")
            _validate_json(v, f"{path}.{k}")
        return
    raise SchemaInvalid(f"unsupported JSON type {type(value).__name__} at {path}")


def strict_json_loads(raw: str | bytes, *, require_object: bool = False) -> Any:
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    try:
        parsed = json.loads(text, object_pairs_hook=_reject_dup_keys, parse_constant=_reject_non_finite)
    except SchemaInvalid:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise SchemaInvalid(f"malformed JSON: {exc}") from exc
    if require_object and not isinstance(parsed, dict):
        raise SchemaInvalid("expected a JSON object")
    _validate_json(parsed)
    return parsed


def strict_json_dumps(obj: Any) -> str:
    _validate_json(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(strict_json_dumps(obj).encode("utf-8")).hexdigest()


def now_ms() -> int:
    return int(clock.now().timestamp() * 1000)


class Store:
    """Single-writer transactional project store over SQLite WAL."""

    def __init__(self, path: Path | str, conn: sqlite3.Connection) -> None:
        self.path = Path(path)
        self.conn = conn
        self._tx_depth = 0

    @classmethod
    def open(cls, path: Path | str) -> "Store":
        db_path = Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        for pragma in _CONN_PRAGMAS:
            conn.execute(pragma)
        store = cls(db_path, conn)
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if has_meta is None:
            conn.executescript(_SCHEMA_SQL.read_text(encoding="utf-8"))
            for pragma in _CONN_PRAGMAS:
                conn.execute(pragma)
            with store.tx():
                conn.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        else:
            row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            if row is None or row["value"] != SCHEMA_VERSION:
                conn.close()
                raise SchemaInvalid(f"incompatible v2 schema version: {row['value'] if row else None!r}")
        return store

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @contextmanager
    def tx(self):
        depth = self._tx_depth
        self.conn.execute("BEGIN IMMEDIATE" if depth == 0 else f"SAVEPOINT sp_{depth}")
        self._tx_depth = depth + 1
        try:
            yield self.conn
        except BaseException:
            self._tx_depth = depth
            if depth == 0:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
            else:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT sp_{depth}")
                self.conn.execute(f"RELEASE SAVEPOINT sp_{depth}")
            raise
        else:
            self._tx_depth = depth
            if depth == 0:
                if self.conn.in_transaction:
                    self.conn.execute("COMMIT")
            else:
                self.conn.execute(f"RELEASE SAVEPOINT sp_{depth}")

    def create_run(
        self, project_ref: str, *, run_id: str | None = None, pins: Mapping[str, Any] | None = None, status: str = "ACTIVE"
    ) -> dict[str, Any]:
        rid = run_id or ids.new_id("run")
        with self.tx():
            self.conn.execute(
                "INSERT INTO runs(run_id, project_ref, status, control_epoch, pins_json) VALUES (?, ?, ?, 0, ?)",
                (rid, project_ref, status, strict_json_dumps(dict(pins or {}))),
            )
        return self.get_run(rid)

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown run_id: {run_id}")
        return {
            "run_id": row["run_id"],
            "project_ref": row["project_ref"],
            "status": row["status"],
            "control_epoch": row["control_epoch"],
            "pins": strict_json_loads(row["pins_json"], require_object=True),
        }

    def set_run_status(self, run_id: str, status: str) -> dict[str, Any]:
        with self.tx():
            if self.conn.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id)).rowcount != 1:
                raise KeyError(f"unknown run_id: {run_id}")
        return self.get_run(run_id)

    def append(
        self, run_id: str, kind: str, actor: str, payload: Mapping[str, Any], *, subject_id: str | None = None, ts: int | None = None
    ) -> int:
        payload_str = strict_json_dumps(dict(payload))
        stamp = now_ms() if ts is None else int(ts)
        with self.tx():
            eid = int(self.conn.execute("SELECT coalesce(max(event_id), 0) + 1 FROM events").fetchone()[0])
            self.conn.execute(
                "INSERT INTO events(event_id, run_id, ts, kind, actor, subject_id, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (eid, run_id, stamp, kind, actor, subject_id, payload_str),
            )
            return eid

    def scan(
        self, run_id: str, *, after_event_id: int = 0, limit: int = 500, kinds: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        params: list[Any] = [run_id, int(after_event_id)]
        sql = "SELECT event_id, run_id, ts, kind, actor, subject_id, payload_json FROM events WHERE run_id=? AND event_id>?"
        if kinds is not None:
            kind_list = list(kinds)
            if not kind_list:
                return []
            sql += f" AND kind IN ({','.join('?' for _ in kind_list)})"
            params.extend(kind_list)
        sql += " ORDER BY event_id ASC LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {
                "event_id": r["event_id"], "run_id": r["run_id"], "ts": r["ts"],
                "kind": r["kind"], "actor": r["actor"], "subject_id": r["subject_id"],
                "payload": strict_json_loads(r["payload_json"], require_object=True),
            }
            for r in rows
        ]

    def _claim_lease(
        self, table: str, key_col: str, key_val: str, owner: str, ttl_seconds: float, now: int | None
    ) -> dict[str, Any]:
        if ttl_seconds <= 0:
            raise SchemaInvalid("lease ttl_seconds must be positive")
        ts = now_ms() if now is None else int(now)
        expires = ts + int(round(ttl_seconds * 1000))
        with self.tx():
            row = self.conn.execute(f"SELECT owner, epoch, expires_at FROM {table} WHERE {key_col}=?", (key_val,)).fetchone()
            if row is None:
                epoch = 1
                self.conn.execute(f"INSERT INTO {table}({key_col}, owner, epoch, expires_at) VALUES (?, ?, ?, ?)", (key_val, owner, epoch, expires))
            elif row["owner"] == owner:
                epoch = int(row["epoch"]) + (1 if int(row["expires_at"]) <= ts else 0)
                self.conn.execute(f"UPDATE {table} SET epoch=?, expires_at=? WHERE {key_col}=?", (epoch, expires, key_val))
            else:
                if int(row["expires_at"]) > ts:
                    raise LeaseHeld(f"{table} for {key_val} is held by {row['owner']!r}", details={key_col: key_val, "holder": row["owner"]})
                epoch = int(row["epoch"]) + 1
                self.conn.execute(f"UPDATE {table} SET owner=?, epoch=?, expires_at=? WHERE {key_col}=?", (owner, epoch, expires, key_val))
        return {key_col: key_val, "owner": owner, "epoch": epoch, "expires_at": expires}

    def _assert_lease(self, table: str, key_col: str, key_val: str, owner: str, epoch: int, now: int | None) -> dict[str, Any]:
        ts = now_ms() if now is None else int(now)
        row = self.conn.execute(f"SELECT owner, epoch, expires_at FROM {table} WHERE {key_col}=?", (key_val,)).fetchone()
        if row is None:
            raise LeaseExpired(f"no lease on {table} for {key_val}")
        if row["owner"] != owner or int(row["epoch"]) != int(epoch):
            raise StaleRevision(f"stale lease on {table} for {key_val}", details={"actual_owner": row["owner"], "actual_epoch": row["epoch"]})
        if int(row["expires_at"]) <= ts:
            raise LeaseExpired(f"lease expired on {table} for {key_val}")
        return {key_col: key_val, "owner": row["owner"], "epoch": int(row["epoch"]), "expires_at": int(row["expires_at"])}

    def claim_coordinator_lease(self, run_id: str, owner: str, ttl_seconds: float = 60.0, *, now: int | None = None) -> dict[str, Any]:
        return self._claim_lease("coordinator_leases", "run_id", run_id, owner, ttl_seconds, now)

    def assert_coordinator_lease(self, run_id: str, owner: str, epoch: int, *, now: int | None = None) -> dict[str, Any]:
        return self._assert_lease("coordinator_leases", "run_id", run_id, owner, epoch, now)

    def claim_job_lease(self, job_id: str, owner: str, ttl_seconds: float = 60.0, *, now: int | None = None) -> dict[str, Any]:
        return self._claim_lease("job_leases", "job_id", job_id, owner, ttl_seconds, now)

    def assert_job_lease(self, job_id: str, owner: str, epoch: int, *, now: int | None = None) -> dict[str, Any]:
        return self._assert_lease("job_leases", "job_id", job_id, owner, epoch, now)

    def begin_idempotent(self, run_id: str, op_id: str, request_sha: str) -> tuple[bool, dict[str, Any] | None]:
        with self.tx():
            row = self.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (run_id, op_id)).fetchone()
            if row is None:
                self.conn.execute("INSERT INTO idempotency(run_id, op_id, request_sha, response_json) VALUES (?, ?, ?, NULL)", (run_id, op_id, request_sha))
                return True, None
            if row["request_sha"] != request_sha:
                raise IdempotencyConflict(f"op_id {op_id!r} reused with different request_sha", details={"run_id": run_id, "op_id": op_id})
            return False, (strict_json_loads(row["response_json"], require_object=True) if row["response_json"] else None)

    def complete_idempotent(self, run_id: str, op_id: str, response: Mapping[str, Any]) -> None:
        with self.tx():
            cur = self.conn.execute(
                "UPDATE idempotency SET response_json=? WHERE run_id=? AND op_id=?",
                (strict_json_dumps(dict(response)), run_id, op_id),
            )
            if cur.rowcount != 1:
                raise KeyError(f"missing idempotency record ({run_id}, {op_id})")

    def enqueue_outbox(self, idempotency_key: str, event_id: int) -> None:
        if not idempotency_key or not isinstance(idempotency_key, str):
            raise SchemaInvalid("outbox idempotency_key must be non-empty string")
        with self.tx():
            self.conn.execute("INSERT INTO outbox(idempotency_key, event_id, acked_at) VALUES (?, ?, NULL)", (idempotency_key, int(event_id)))

    def ack(self, idempotency_key: str, *, now: int | None = None) -> bool:
        ts = now_ms() if now is None else int(now)
        with self.tx():
            return self.conn.execute(
                "UPDATE outbox SET acked_at=coalesce(acked_at, ?) WHERE idempotency_key=?", (ts, idempotency_key)
            ).rowcount == 1

    def pending_outbox(self, run_id: str | None = None) -> list[dict[str, Any]]:
        base = (
            "SELECT o.idempotency_key, o.event_id, e.run_id, e.kind, e.subject_id, e.payload_json "
            "FROM outbox o JOIN events e ON o.event_id=e.event_id WHERE o.acked_at IS NULL"
        )
        rows = (
            self.conn.execute(base + " AND e.run_id=? ORDER BY o.event_id ASC", (run_id,)).fetchall()
            if run_id is not None
            else self.conn.execute(base + " ORDER BY o.event_id ASC").fetchall()
        )
        return [
            {
                "idempotency_key": r["idempotency_key"], "event_id": r["event_id"], "run_id": r["run_id"],
                "kind": r["kind"], "subject_id": r["subject_id"],
                "payload": strict_json_loads(r["payload_json"], require_object=True),
            }
            for r in rows
        ]

    def seal_idempotent(
        self,
        run_id: str,
        op_id: str,
        request_payload: Mapping[str, Any],
        *,
        actor: str,
        kind: str,
        payload: Mapping[str, Any],
        outbox_key: str,
        subject_id: str | None = None,
        coordinator_lease: tuple[str, int] | None = None,
        after_commit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Generic atomic idempotent seal transaction (crash-point 8 and Stage 1 publish)."""
        req_sha = canonical_sha256(dict(request_payload))
        with self.tx():
            if coordinator_lease is not None:
                self.assert_coordinator_lease(run_id, coordinator_lease[0], coordinator_lease[1])
            is_new, existing = self.begin_idempotent(run_id, op_id, req_sha)
            if not is_new and existing is not None:
                return existing
            event_id = self.append(run_id, kind, actor, payload, subject_id=subject_id)
            self.enqueue_outbox(outbox_key, event_id)
            response = {
                "run_id": run_id, "op_id": op_id, "request_sha": req_sha,
                "event_id": event_id, "outbox_key": outbox_key, "subject_id": subject_id, "sealed": True,
            }
            self.complete_idempotent(run_id, op_id, response)
        if after_commit_hook is not None:
            after_commit_hook(response)
        return response


open_store = Store.open
__all__ = ["SCHEMA_VERSION", "Store", "canonical_sha256", "now_ms", "open_store", "strict_json_dumps", "strict_json_loads"]
