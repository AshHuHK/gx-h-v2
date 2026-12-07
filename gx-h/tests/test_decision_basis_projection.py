"""Read one enacted decision through the Web and the exported report at the same cursor."""
import http.client
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from gx_core.p0 import research_report, v621_metrics
from gx_core.web.http import BASE, make_server
from tests import test_metric_render_receipts as archives
from tests.record_metric_render_archive import record


class DecisionBasisProjection(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def historical(self, sha):
        return archives.HistoricalMetricRendering.historical(self, sha)

    def compare_at(self, data, state, cursor, *, published=True):
        rid = data["run_id"]
        with archives.read_only(state / "gx.db") as db:
            project, = db.execute("SELECT project_ref FROM runs WHERE run_id=?", (rid,)).fetchone()
            query = {"decision_ref": [data["decision"]], "before_event": [str(cursor)]}
            with make_server(state, project, 0, run_id=rid) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
                thread.start()
                try:
                    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as client:
                        client.request("GET", f"{BASE}/{project}/basis?" + urlencode(query, doseq=True))
                        response = client.getresponse()
                        document = json.loads(response.read())
                        self.assertEqual(response.status, 200 if published else 400, document)
                finally:
                    server.shutdown()
                    thread.join()
            if not published:
                self.assertIn("not published", document["error"])
                with self.assertRaisesRegex(ValueError, "not published"):
                    research_report.export(db, rid, state, {}, as_of_seq=cursor)
                return
            files = research_report.export(db, rid, state, {}, as_of_seq=cursor)

        decision, = document["lead_decisions"]
        report = json.loads(Path(files["result"]).read_bytes())
        final = report["final_decision"]
        self.assertEqual(document["through_event"], report["report_view"]["as_of_seq"])
        self.assertEqual(decision["decision_ref"], final["decision_ref"])
        self.assertEqual(decision["rationale"], final["rendered"]["rationale"])
        self.assertEqual(decision["rendered"], final["rendered"])
        self.assertIn(decision["rationale"], Path(files["report"]).read_text())
        for key in ("used_readings", "render_version", "render_note"):
            self.assertEqual(decision[key], final[key], key)
        # Verify the public boundary after serialization and the old report field used by clients.
        self.assertEqual(decision["used_readings"], final["used_endpoints"])
        reading, = decision["used_readings"]
        self.assertEqual(reading["reading"]["display"], "49/164 (0.299)")
        return final

    def test_current_decision_over_http(self):
        data = record(self.directory)
        state = Path(data["state"])
        with archives.read_only(state / "gx.db") as conn:
            cursor = research_report.completed_close(conn, data["run_id"])["closed_event"]
        final = self.compare_at(data, state, cursor)
        self.assertEqual(final["rendered"]["rationale"], archives.RATIO)
        self.assertEqual(final["render_version"], v621_metrics.ATOMIC_TEMPLATE)
        self.assertIsNone(final["render_note"])

    def test_both_historical_dialects_at_close_and_after_withdrawal(self):
        for sha, wording, version in ((archives.LEGACY, archives.PERCENT, v621_metrics.SUFFIX_TEMPLATE),
                                      (archives.ATOMIC, archives.RATIO, v621_metrics.ATOMIC_TEMPLATE)):
            with self.subTest(writer=sha):
                data = self.historical(sha)
                state = Path(data["state"])
                archive = Path(data["paths"]["result"])
                sealed = archive.read_bytes()
                closure = json.loads(sealed)["closure"]
                committed, close = closure["committed_event"], closure["closed_event"]
                self.assertLess(committed, close)
                target = self.directory / ("review-" + sha)
                target.mkdir()
                (target / "artifacts").symlink_to(state / "artifacts", target_is_directory=True)
                shutil.copytree(archive.parent, target / "research" / data["run_id"])
                with archives.read_only(state / "gx.db") as original, closing(sqlite3.connect(target / "gx.db")) as copy:
                    original.backup(copy)
                self.compare_at(data, target, committed - 1, published=False)
                adopted = self.compare_at(data, target, committed)
                self.assertEqual(adopted["rendered"]["rationale"], archives.RAW)
                self.assertIsNone(adopted["render_version"])
                self.assertIn("历史措辞无法精确还原", adopted["render_note"])
                final = self.compare_at(data, target, close)
                self.assertEqual((final["rendered"]["rationale"], final["render_version"]), (wording, version))
                self.assertIsNone(final["render_note"])
                with closing(sqlite3.connect(target / "gx.db")) as copy:
                    with copy:
                        copy.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?",
                                     (data["source"],))
                    head, = copy.execute("SELECT max(event_id) FROM events").fetchone()
                self.assertGreater(head, close)
                final = self.compare_at(data, target, head)
                self.assertEqual((final["rendered"]["rationale"], final["render_version"]), (wording, version))
                review, = (r for r in final["source_retraction_review"] if r["source_ref"] == data["source"])
                self.assertEqual(review["current"], "RETRACTED")
                self.assertEqual(sealed, archive.read_bytes())

    def test_missing_historical_edition_keeps_statement_binding_and_note(self):
        data = self.historical(archives.LEGACY)
        state, copied = Path(data["state"]), self.directory / "ledger-only"
        copied.mkdir()
        (copied / "artifacts").symlink_to(state / "artifacts", target_is_directory=True)
        with archives.read_only(state / "gx.db") as original, closing(sqlite3.connect(copied / "gx.db")) as db:
            original.backup(db)
            close = research_report.completed_close(original, data["run_id"])["closed_event"]
        final = self.compare_at(data, copied, close)
        self.assertEqual(final["rendered"]["rationale"], archives.RAW)
        self.assertIsNone(final["render_version"])
        self.assertIn("历史措辞无法精确还原", final["render_note"])


if __name__ == "__main__":
    unittest.main()
