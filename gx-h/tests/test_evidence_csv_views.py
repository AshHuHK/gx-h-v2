"""One parse of sealed bytes through byte pages, endpoint readers and report counts."""
import codecs
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import tabular
from gx_core.p0 import research_report, v621_metrics
from tests.test_wave2_brain_autonomy import _open_wave25_study


class EvidenceCsvViews(unittest.TestCase):
    def test_bom_and_quoted_newline_match_across_reads_and_close(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        text = '"départ\nterminus",10\r\n"retour",20\r\n'
        raw = codecs.BOM_UTF8 + text.encode("utf-8")
        inputs = []
        for n, charset in enumerate(("", "; charset=utf-8", "; charset=UTF8")):
            p = root / f"routes-{n}.csv"
            p.write_bytes(raw)
            inputs.append({"role": "observations", "path": str(p), "media_type": "text/csv; header=absent" + charset})
        s = _open_wave25_study(self, input_files=inputs)
        with patch.object(tabular, "_parse_table", wraps=tabular._parse_table) as parse:
            for n, ref in enumerate(s.materials):
                answer = s.call(s.lead, "gx_read_artifact", {"ref": ref}, f"read-{n}")
                self.assertEqual(answer["content"], text)
                meta = answer["metadata"]
                self.assertEqual((meta["table_view"]["csv_records"], meta["table_view"]["observation_count"],
                                  meta["table_view"]["charset"]), (2, 2, "utf-8-sig"))
                self.assertEqual(meta["returned_bytes"], len(raw))
            s.call(s.lead, "gx_close_run", {"conclusion": "Reviewed the station table.",
                   "evidence_refs": s.materials, "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
            s.advance()
            out = research_report.export(s.conn, s.run_id, root, {})
            self.assertLessEqual(parse.call_count, 1)
        result = json.loads(Path(out["result"]).read_bytes())
        counts = result["source_record_counts"]
        self.assertEqual(counts, dict.fromkeys(s.materials, 2))
        for ref in counts:
            self.assertIn(ref + " contains 2 records", Path(out["report"]).read_text())

    def test_declared_meaning_is_part_of_the_cache_key(self):
        raw = b'word,value\r\n\x80,1\r\n'
        def view(media):
            fmt = tabular.TableFormat.for_artifact(media, "sample.csv")
            return tabular.table_view(raw, fmt)
        latin = view("text/csv; charset=latin-1; header=present")
        self.assertIs(latin, view('text/csv; header="present"; charset=iso-8859-1; header=present'))
        self.assertEqual(latin.rows[1][0], "\x80")
        self.assertEqual(view("text/csv; charset=windows-1252; header=present").rows[1][0], "€")
        self.assertEqual(latin.observation_count, 1)
        for suffix in ("", "; header=present; header=absent"):
            other = view("text/csv; charset=iso-8859-1" + suffix)
            self.assertEqual((len(other.rows), other.observation_count), (2, None))

    def test_named_csv_endpoint_uses_declared_codec_and_header_semantics(self):
        raw = b"caf\xe9,amount\r\n10,42\r\n"
        reader = "csv-row/1"
        self.assertEqual(v621_metrics._read(raw, reader, "data.csv", "text/csv; charset=latin-1; header=present"),
                         {"café": 10, "amount": 42})
        for header in ("absent", "absent; header=present"):
            with self.assertRaises(ValueError):
                v621_metrics._read(raw, reader, "data.csv", "text/csv; charset=latin-1; header=" + header)
