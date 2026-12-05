"""Check authorship, evidence ranges and all-or-nothing validation through a real close."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, rule

from gx_core.p0 import research_page, research_report
from gx_core.p0.report_view import ReportView
from tests.test_wave2_brain_autonomy import _open_wave25_study


def close_notice(case, conclusion, notice):
    work = Path(case.enterContext(tempfile.TemporaryDirectory()))
    original = work / "field-notes.txt"
    original.write_text(notice)
    study = _open_wave25_study(case, input_files=[{"path": str(original), "role": "source"}])
    ref, = study.materials
    study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read")
    receipt = study.call(study.lead, "gx_close_run", {"conclusion": conclusion, "evidence_refs": [ref],
                       "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
    case.assertEqual(receipt["outcome"], "adopted")
    study.advance()
    return study, work


def files_at(folder):
    return {str(f.relative_to(folder)): f.read_bytes() for f in folder.rglob("*") if f.is_file()}


COMMENTS = ("<!-- /gx:lead -->", "<!-- /gx:reference.0 -->", "<!-- /gx:sources -->",
            "<!-- observation from the field -->")
TEXT = "原件 🧪 café \N{GREEK CAPITAL LETTER DELTA}."


def check_sections(paths, conclusion, notice):
    doc = json.loads(Path(paths["result"]).read_bytes())
    assert doc["goal_status"] == "CLOSED"
    view = ReportView.from_document(doc)
    assert view.sections.interpretation.conclusion == conclusion
    assert [r.quote for r in view.sections.references] == [notice]
    ranges = {}
    rendered = research_page.page(view, regions=ranges)
    assert Path(paths["report"]).read_bytes() == rendered.encode()
    a, b = ranges["lead"]
    assert conclusion in rendered[a:b] and notice not in rendered[a:b]
    a, b = ranges["reference.0"]
    assert notice in rendered[a:b] and conclusion not in rendered[a:b]
    start, end = ranges["sources"]
    assert start <= a <= b <= end


class ReportPublication(unittest.TestCase):
    def test_authored_comments_are_contents_of_their_own_sections(self):
        literal = " ".join(COMMENTS)
        conclusion = f"Lead {TEXT} {literal} Weekend only."
        notice = f"Source {TEXT} {literal} Service resumed."
        study, directory = close_notice(self, conclusion, notice)
        files = research_report.export(study.conn, study.run_id, directory, {})
        check_sections(files, conclusion, notice)

    def test_a_changed_companion_is_rejected_before_publication(self):
        from gx_core.native_release import write_native_bytes
        study, directory = close_notice(self, "Reviewed.", "Verified original.")
        def stage_file(path, data):
            if path.name == "DECISION.md":
                data = b"A different decision."
            write_native_bytes(path, data)
        target = directory / "new-destination"
        with patch("gx_core.native_release.write_native_bytes", side_effect=stage_file), self.assertRaisesRegex(
                ValueError, "DECISION.md"):
            research_report.export(study.conn, study.run_id, target, {})
        self.assertEqual(files_at(target), {})

    def test_validation_failure_cleans_first_and_revised_report_groups(self):
        study, directory = close_notice(self, "Observed weekend service.", "The stop opens on weekends.")
        saved = research_report.export(study.conn, study.run_id, directory, {})
        sealed = files_at(Path(saved["report"]).parent)
        for root in (directory / "fresh", directory):
            report_dir = root / "research" / study.run_id
            before = files_at(report_dir)
            def reject(view, result, report, **kwargs):
                self.assertEqual(result.parent, report.parent)
                self.assertTrue((result.parent / "DECISION.md").is_file())
                self.assertEqual(result.stat().st_dev, (root / "research").stat().st_dev)
                self.assertNotEqual(result.parent, report_dir)
                raise ValueError("verification interrupted")
            with patch("gx_core.p0.report_view.verify_export", side_effect=reject), self.assertRaisesRegex(
                    ValueError, "verification interrupted"):
                research_report.export(study.conn, study.run_id, root, {"revision": 2})
            self.assertEqual(files_at(report_dir), before)
        self.assertEqual(files_at(Path(saved["report"]).parent), sealed)

    def test_interrupted_publish_preserves_verified_edition_and_can_retry(self):
        study, directory = close_notice(self, "Weekend hours confirmed.", "Saturday hours apply.")
        prior = research_report.export(study.conn, study.run_id, directory, {})
        baseline = files_at(directory / "research")
        latest = Path(prior["latest_dir"])
        self.assertEqual(latest.resolve(), Path(prior["report"]).parent)
        verified = []
        rename = os.rename

        def interrupt_directory_install(source, target):
            source, target = Path(source), Path(target)
            if source.is_dir() and target.parent.name == "source-review":
                self.assertFalse(target.exists())
                self.assertEqual({p.name for p in source.iterdir()}, {"DECISION.md", "REPORT.md", "result.json"})
                self.assertEqual(files_at(latest.resolve()), files_at(Path(prior["report"]).parent))
                verified.append(target)
                raise OSError("interrupted directory publish")
            return rename(source, target)

        with patch("os.rename", side_effect=interrupt_directory_install), self.assertRaisesRegex(
                OSError, "interrupted directory publish"):
            research_report.export(study.conn, study.run_id, directory, {"edition": 2})
        target, = verified
        self.assertFalse(target.exists())
        self.assertEqual(latest.resolve(), Path(prior["report"]).parent)
        self.assertEqual(files_at(directory / "research"), baseline)
        retried = research_report.export(study.conn, study.run_id, directory, {"edition": 2})
        self.assertNotEqual(prior["report"], retried["report"])
        check_sections(retried, "Weekend hours confirmed.", "Saturday hours apply.")
        self.assertEqual(Path(retried["latest_dir"]), latest)
        self.assertEqual(latest.resolve(), Path(retried["report"]).parent)
        self.assertEqual(json.loads((latest / "result.json").read_bytes())["invocation"], {"edition": 2})
        self.assertEqual(json.loads(Path(prior["result"]).read_bytes())["invocation"], {})



    def test_named_second_edition_switches_only_after_every_file_is_ready(self):
        study, directory = close_notice(self, "Measured with qualifications.", "Original archive.")
        prior = research_report.export(study.conn, study.run_id, directory, {})
        current = Path(prior["latest_dir"])
        previous = current.resolve()
        replace = os.replace

        def interrupt_pointer(source, target):
            if Path(target) == current:
                staged = (current.parent / os.readlink(source)).resolve()
                self.assertEqual(set(files_at(staged)), {"custom.md", "DECISION.md", "result.json"})
                self.assertEqual(current.resolve(), previous)
                raise OSError("interrupted latest pointer switch")
            return replace(source, target)

        with patch("os.replace", side_effect=interrupt_pointer), self.assertRaisesRegex(OSError, "pointer switch"):
            research_report.export(study.conn, study.run_id, directory, {"edition": 2}, report_name="custom.md")
        self.assertEqual(current.resolve(), previous)
        self.assertTrue((current / "REPORT.md").is_file())
        outputs = research_report.export(study.conn, study.run_id, directory, {"edition": 2}, report_name="custom.md")
        self.assertEqual(Path(outputs["report"]).name, "custom.md")
        self.assertEqual(current.resolve(), Path(outputs["report"]).parent)
        self.assertEqual((current / "custom.md").read_bytes(), Path(outputs["report"]).read_bytes())
        self.assertEqual(json.loads((current / "result.json").read_bytes())["invocation"], {"edition": 2})


    def test_concurrent_first_exports_each_publish_one_intact_edition(self):
        study, directory = close_notice(self, "A provisional result.", "The schedule is provisional.")
        target = directory / "new-repository"
        both_validated = Barrier(2)
        from gx_core.p0.report_view import verify_export

        def rendezvous(*args, **kwargs):
            verify_export(*args, **kwargs)
            both_validated.wait(timeout=20)

        def export(edition):
            uri = (study.state / "gx.db").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as reader:
                reader.row_factory = sqlite3.Row
                return research_report.export(reader, study.run_id, target, {"edition": edition})

        with patch("gx_core.p0.report_view.verify_export", side_effect=rendezvous), ThreadPoolExecutor(2) as workers:
            first, second = list(workers.map(export, (1, 2)))
        self.assertNotEqual(first["result"], second["result"])
        for edition, files in enumerate((first, second), start=1):
            check_sections(files, "A provisional result.", "The schedule is provisional.")
            self.assertEqual(json.loads(Path(files["result"]).read_bytes())["invocation"], {"edition": edition})
        self.assertIn(Path(first["latest_dir"]).resolve(), {Path(files["result"]).parent for files in (first, second)})


class ExportHistory(RuleBasedStateMachine):
    """A closed study may export multiple versions and retry a failed publication."""
    @initialize(comment=st.sampled_from(COMMENTS), wording=st.text(
        alphabet="αé甲🧪 abc.\n", min_size=1, max_size=30))
    def start(self, comment, wording):
        self.case = unittest.TestCase()
        self.conclusion = f"Analysis {comment} {wording} Qualified."
        self.notice = f"Source {comment} Still conditional."
        self.study, directory = close_notice(self.case, self.conclusion, self.notice)
        self.target = directory / "exports"
        self.sealed = {}

    @rule(edition=st.integers(0, 2), fail=st.booleans())
    def publish(self, edition, fail):
        before = files_at(self.target)
        args = self.study.conn, self.study.run_id, self.target, {"edition": edition}
        if fail:
            with patch("gx_core.p0.report_view.verify_export", side_effect=ValueError("reject staged group")):
                with self.case.assertRaisesRegex(ValueError, "reject staged group"):
                    research_report.export(*args)
            assert files_at(self.target) == before
        else:
            paths = research_report.export(*args)
            check_sections(paths, self.conclusion, self.notice)
            edition_files = {name: Path(paths[name]).read_bytes() for name in ("report", "result")}
            assert self.sealed.setdefault(edition, edition_files) == edition_files
            after = files_at(self.target)
            assert all(after[path] == content for path, content in before.items())

    def teardown(self):
        self.case.doCleanups()


TestExportHistory = ExportHistory.TestCase
TestExportHistory.settings = settings(max_examples=7, stateful_step_count=5, deadline=None, derandomize=True,
                                      database=None)
