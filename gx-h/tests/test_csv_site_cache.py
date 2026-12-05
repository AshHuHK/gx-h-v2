"""Actual independent processes reuse a parsed CSV while keeping byte custody instance-local."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService, tabular
from gx_core.p0 import conversation, conversation_delivery, v621_metrics
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


def probe(db, rid, ref, operation, readonly):
    if readonly:
        conn = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
    else:
        conn = store.connect(db)
    with closing(conn), patch.object(tabular, "_parse_table", wraps=tabular._parse_table) as parse:
        assets = ArtifactService(conn)
        if operation == "count":
            value = v621_metrics._source_record_count(assets, rid, ref)
        elif operation == "endpoint":
            meta = assets.describe(ref)
            raw = assets.read_bytes(ref, expected_sha256=meta["sha256"])
            value = v621_metrics._read(raw, "csv-row/1", meta["rel_path"], meta["media_type"],
                                       assets=assets, verified_sha=meta["sha256"])
        else:
            value = assets.get(ref)["metadata"]["table_view"]
        print(json.dumps({"parses": parse.call_count, "value": value, "pid":os.getpid()}))


class CsvSiteCache(unittest.TestCase):
    def setUp(self):
        d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inputs = []
        for i, meaning in enumerate(("windows-1252; header=present", "latin1; header=present", "windows-1252; header=absent")):
            path = d / f"table{i}.csv"
            path.write_bytes(b"station,value\r\n\x80,12\r\n")
            inputs.append({"path":str(path), "role":"observations", "media_type":"text/csv; charset="+meaning})
        self.study = _open_wave25_study(self, input_files=inputs)
        self.db = self.study.state / "gx.db"

    def command(self, ref, op, rid=None, readonly=False):
        return [sys.executable, "-B", str(Path(__file__).resolve()), str(self.db), rid or self.study.run_id, ref,
                op, "ro" if readonly else "rw"]

    def probe(self, ref, op, **kwargs):
        result = subprocess.run(self.command(ref, op, **kwargs), capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    def test_warm_successor_and_other_declarations_are_independent_across_processes(self):
        s = self.study
        ref, latin, no_header = s.materials
        first = self.probe(ref, "read")
        endpoint = self.probe(ref, "endpoint")
        self.assertEqual((first["parses"], endpoint["parses"]), (1, 0))
        self.assertNotEqual(first["pid"], endpoint["pid"])
        self.assertEqual(endpoint["value"]["station"], "€")
        changed = self.probe(latin, "endpoint")
        self.assertEqual((changed["parses"], changed["value"]["station"]), (1, "\x80"))
        absent = self.probe(no_header, "count")
        self.assertEqual((absent["parses"], absent["value"]), (1, 2))
        answer = s.call(s.lead, "gx_read_artifact", {"ref":ref}, "read-primary")
        self.assertEqual(answer["metadata"]["table_view"]["observation_count"], 1)
        s.call(s.lead, "gx_close_run", {"conclusion":"Reviewed the station table.", "evidence_refs":[ref],
               "stop_reason":"SCIENTIFIC_COMPLETION", "unresolved":[]}, "close")
        s.advance()
        mid, request = "continue-table", "Revisit the station table."
        conversation.send(s.conn, s.run_id, request, mid, successor={"parent_material_refs":[ref]})
        (options,) = s.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?", (mid,)).fetchone()
        child = conversation_delivery.start_successor(s.conn, s.state, s.run_id, mid, request,
                                                     json.loads(options), native_owner=True)["run_id"]
        (doc,) = s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child,)).fetchone()
        successor = json.loads(doc)["files"][0]["artifact_ref"]
        self.assertNotEqual(ref, successor)
        observed = self.probe(successor, "count", rid=child)
        self.assertEqual((observed["parses"], observed["value"]), (0, 1))

    def test_concurrent_first_read_atomic_repair_and_read_only_replay(self):
        ref = self.study.materials[0]
        directory = self.study.state / "cache" / "table-views"
        self.assertEqual(self.probe(ref, "count", readonly=True)["parses"], 1)
        self.assertFalse(directory.exists())
        left, right = [subprocess.Popen(self.command(ref, op), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True) for op in ("endpoint", "count")]
        observations = []
        for process in (left, right):
            stdout, stderr = process.communicate()
            self.assertEqual(process.returncode, 0, stderr)
            observations.append(json.loads(stdout))
        self.assertEqual(sorted(r["parses"] for r in observations), [0, 1])
        cache, = [p for p in directory.rglob("*") if p.is_file() and p.suffix != ".lock"]
        original = cache.read_bytes()
        cache.write_bytes(b"damaged view")
        frozen = hashlib.sha256(cache.read_bytes()).digest()
        readonly = self.probe(ref, "count", readonly=True)
        self.assertEqual((readonly["parses"], readonly["value"]), (1,1))
        self.assertEqual(hashlib.sha256(cache.read_bytes()).digest(), frozen)
        repaired = self.probe(ref, "count")
        self.assertEqual((repaired["parses"], repaired["value"]), (1,1))
        self.assertEqual(cache.read_bytes(), original)
        self.assertEqual(self.probe(ref, "count", readonly=True)["parses"], 0)
        # A valid derived view cannot authorize or certify a damaged sealed original.
        rel, ns = self.study.conn.execute("SELECT rel_path,namespace FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
        (self.study.state / "artifacts" / ns / rel).write_bytes(b"altered")
        failed = subprocess.run(self.command(ref, "read"), capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("ArtifactHashMismatch", failed.stderr)


if __name__ == "__main__":
    probe(*sys.argv[1:5], readonly=sys.argv[5] == "ro")
