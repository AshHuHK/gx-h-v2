"""One interpretation of a sealed CSV stream, independent of who may read it."""
from __future__ import annotations

import codecs
from collections import OrderedDict
from concurrent.futures import Future
import csv
from dataclasses import dataclass
from email.message import Message
from email.utils import collapse_rfc2231_value
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock


PARSER_VERSION = "gx.csv/1"


def parsed_content_type(media_type: str | None) -> Message:
    declaration = Message()
    declaration["Content-Type"] = media_type or "application/octet-stream"
    return declaration


def _charset(name, tabular):
    try:
        canonical = codecs.lookup(name).name
    except LookupError:
        return name.lower()
    return "utf-8-sig" if tabular and canonical == "utf-8" else canonical


def artifact_text_encoding(media_type: str | None, name: str = "") -> str:
    fmt = TableFormat.for_artifact(media_type, name)
    return fmt.charset if fmt else _charset(parsed_content_type(media_type).get_content_charset() or "utf-8", False)


@dataclass(frozen=True)
class TableFormat:
    charset: str
    dialect: str
    header: str

    @classmethod
    def for_artifact(cls, media_type: str | None, name: str) -> TableFormat | None:
        declaration = parsed_content_type(media_type)
        media = declaration.get_content_type()
        if media in {"application/octet-stream", "text/plain"}:
            media = {".csv": "text/csv", ".tsv": "text/tab-separated-values"}.get(
                "." + name.rsplit(".", 1)[-1].lower(), media)
        if media not in {"text/csv", "text/tab-separated-values"}:
            return None
        # get_param resolves quoting. Inspect every occurrence to retain contradictions.
        headers = {collapse_rfc2231_value(v or "").lower() for k, v in declaration.get_params()[1:] if k == "header"}
        charsets = {_charset(collapse_rfc2231_value(v or ""), True) for k, v in declaration.get_params()[1:] if k == "charset"}
        header = collapse_rfc2231_value(declaration.get_param("header") or "").lower()
        if headers not in ({"present"}, {"absent"}):
            header = "conflict" if headers else "present" if media == "text/tab-separated-values" else "unknown"
        charset = _charset(declaration.get_content_charset() or "utf-8", True) if len(charsets) <= 1 else "conflict"
        return cls(charset, "excel-tab" if media == "text/tab-separated-values" else "excel", header)


@dataclass(frozen=True)
class TableView:
    blob_sha: str
    format: TableFormat
    rows: tuple[tuple[str, ...], ...]
    issue: str | None = None
    parser_version: str = PARSER_VERSION

    @property
    def observation_count(self) -> int | None:
        if self.issue or self.format.header not in {"present", "absent"}:
            return None
        if self.format.header == "present" and not self.rows:
            return None
        return len(self.rows) - int(self.format.header == "present")

    def named_record(self) -> dict[str, str]:
        """The csv-row/1 method declaration supplies a header convention for legacy output."""
        if self.issue:
            raise ValueError(self.issue)
        if self.format.header in {"absent", "conflict"} or len(self.rows) != 2:
            raise ValueError("single-record CSV projection requires one unambiguous header and record")
        header, row = self.rows
        if not row or len(header) != len(row) or not all(header) or len(set(header)) != len(header):
            raise ValueError("single-record CSV projection requires one unambiguous header and record")
        return dict(zip(header, row))

    def description(self) -> dict:
        return {"parser_version": self.parser_version, "blob_sha": self.blob_sha, "charset": self.format.charset,
                "dialect": self.format.dialect, "header": self.format.header,
                "csv_records": None if self.issue else len(self.rows),
                "observation_count": self.observation_count, "issue": self.issue}


# Cached values contain only parsed bytes. Artifact access, receipt and source
# identity always belong to the caller. Eviction only changes the cost of a re-read.
_views: OrderedDict[tuple[str, str, str, str, str], TableView] = OrderedDict()
_parsing: dict[tuple, Future] = {}
_lock = Lock()


def _parse_table(raw: bytes | bytearray, fmt: TableFormat, digest: str) -> TableView:
    try:
        with io.TextIOWrapper(io.BytesIO(raw), encoding=fmt.charset, newline="") as stream:
            rows = tuple(tuple(row) for row in csv.reader(stream, dialect=fmt.dialect, strict=True) if row)
        return TableView(digest, fmt, rows)
    except (LookupError, UnicodeError, csv.Error) as exc:
        return TableView(digest, fmt, (), str(exc))


@dataclass(frozen=True)
class TableCache:
    directory: Path
    writable: bool

    def path(self, key):
        token = hashlib.sha256(json.dumps(key, ensure_ascii=True).encode()).hexdigest()
        return self.directory / token[:2] / token

    def populated(self, key):
        try:
            return self.path(key).is_file()
        except OSError:
            return False

    @staticmethod
    def load(path, key, fmt):
        try:
            with path.open("rb") as stream:
                checksum = stream.read(32)
                payload = stream.read()
            if hashlib.sha256(payload).digest() == checksum:
                saved_key, rows, issue = json.loads(payload)
                if saved_key == list(key):
                    return TableView(key[0], fmt, tuple(map(tuple, rows)), issue, key[4])
        except (OSError, ValueError, TypeError):
            pass
        return None

    def obtain(self, key, fmt, build):
        path = self.path(key)
        cached = self.load(path, key, fmt)
        if cached is not None:
            return cached
        if not self.writable:
            return build()
        view = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.with_suffix(".lock").open("ab") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                view = self.load(path, key, fmt)
                if view is None:
                    view = build()
                    payload = json.dumps((key, view.rows, view.issue), ensure_ascii=False,
                                         separators=(",", ":")).encode()
                    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
                        try:
                            staged.write(hashlib.sha256(payload).digest())
                            staged.write(payload)
                            staged.close()
                            os.replace(staged.name, path)
                        finally:
                            Path(staged.name).unlink(missing_ok=True)
        except OSError:
            return view if view is not None else build()
        return view


def table_view(raw: bytes | bytearray, fmt: TableFormat, *, verified_sha: str | None = None,
               cache: TableCache | None = None) -> TableView:
    digest = verified_sha or hashlib.sha256(raw).hexdigest()
    key = digest, fmt.charset, fmt.dialect, fmt.header, PARSER_VERSION
    with _lock:
        known = _views.get(key)
        if known is not None and (cache is None or not cache.writable or cache.populated(key)):
            _views.move_to_end(key)
            return known
        flight_key = (key, cache)
        flight = _parsing.get(flight_key)
        owner = flight is None
        if owner:
            flight = _parsing[flight_key] = Future()
    if not owner:
        return flight.result()
    try:
        def build():
            return known if known is not None else _parse_table(raw, fmt, digest)
        view = cache.obtain(key, fmt, build) if cache is not None else build()
        with _lock:
            _views[key] = view
            if len(_views) > 32:
                _views.popitem(last=False)
        flight.set_result(view)
        return view
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    finally:
        with _lock:
            del _parsing[flight_key]
