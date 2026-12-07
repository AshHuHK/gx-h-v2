"""Re-execute two historical .4 writers and replay their actual sealed CPU decisions."""
import json
import os
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v621_metrics, v621_policy
from tests.record_metric_render_archive import record


PRODUCT = Path(__file__).resolve().parents[2]
LEGACY = "d66b0746"
ATOMIC = "badc6fdf"
RAW = "Coverage {{metric:coverage}} percent."
PERCENT = "Coverage 29.878048780487804878048780487804878048780487804878 percent."
RATIO = "Coverage 49/164 (0.299) percent."


def read_only(database):
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def checkout(sha, directory):
    """Use an existing clean pinned checkout, or extract the tracked commit in isolation."""
    def git(*args):
        return subprocess.check_output(["git", "-C", str(PRODUCT), *args], text=True).strip()
    full = git("rev-parse", sha + "^{commit}")
    for block in git("worktree", "list", "--porcelain").split("\n\n"):
        info = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if info.get("HEAD") == full and not git("-C", info["worktree"], "status", "--porcelain", "--untracked-files=no"):
            return Path(info["worktree"])
    path = directory / ("writer-" + sha)
    path.mkdir()
    archive = path.with_suffix(".tar")
    git("archive", "--format=tar", "--output", str(archive), full)
    with tarfile.open(archive) as bundle:
        bundle.extractall(path, filter="data")
    archive.unlink()
    return path


class HistoricalMetricRendering(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def historical(self, sha, *, paused=False, deployment=None):
        repo = checkout(sha, self.directory)
        if deployment:
            # The real native release marker pins the absolute installation path.
            # Upgrade a private deployment in place, just as on a site installation.
            shutil.copytree(repo, deployment, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
            repo = deployment
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE":"1", "PYTHONPATH":os.pathsep.join(
            str(path) for path in (repo, repo / "gx-h", repo / "gx-h/tests"))}
        capture = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("record_metric_render_archive.py")),
                                  str(self.directory / sha), *(["--paused"] if paused else [])],
                                 cwd=repo, env=env, check=True, text=True, stdout=subprocess.PIPE)
        return json.loads(capture.stdout)

    def export(self, conn, rid, root, **kwargs):
        files = research_report.export(conn, rid, root, {}, **kwargs)
        return json.loads(Path(files["result"]).read_bytes()), Path(files["report"]).read_text()

    def test_two_unversioned_writers_and_later_withdrawal(self):
        for sha, wording in ((LEGACY, PERCENT), (ATOMIC, RATIO)):
            with self.subTest(writer=sha):
                data = self.historical(sha)
                state, rid = Path(data["state"]), data["run_id"]
                sealed = Path(data["paths"]["result"])
                original = sealed.read_bytes()
                close_seq = json.loads(original)["closure"]["closed_event"]
                self.assertEqual(json.loads(original)["final_decision"]["rendered"]["rationale"], wording)
                # Exercise a new export directory and a read-only historical database.
                target = self.directory / ("rebuild-" + sha)
                target.mkdir()
                (target / "artifacts").symlink_to(state / "artifacts", target_is_directory=True)
                with read_only(state / "gx.db") as conn:
                    result, page = self.export(conn, rid, target, as_of_seq=close_seq)
                    self.assertEqual(result["final_decision"]["rendered"]["rationale"], wording)
                    self.assertIn(wording, page)
                    # The original ledger stays sealed; apply the later event only to the copy.
                    mutable = sqlite3.connect(target / "gx.db", isolation_level=None)
                    conn.backup(mutable)
                with closing(mutable):
                    mutable.row_factory = sqlite3.Row
                    changed = mutable.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (data["source"],))
                    self.assertEqual(changed.rowcount, 1)
                    current, page = self.export(mutable, rid, target)
                    self.assertGreater(current["report_view"]["as_of_seq"], close_seq)
                    review, = [r for r in current["final_decision"]["source_retraction_review"]
                               if r["source_ref"] == data["source"]]
                    self.assertEqual(review["current"], "RETRACTED")
                    self.assertEqual(current["final_decision"]["rendered"]["rationale"], wording)
                    self.assertIn(wording, page)
                self.assertEqual(sealed.read_bytes(), original)

    def test_unproven_historical_wording_keeps_decision_and_bound_reading(self):
        data = self.historical(LEGACY)
        state, rid = Path(data["state"]), data["run_id"]
        target = self.directory / "ledger-only"
        target.mkdir()
        (target / "artifacts").symlink_to(state / "artifacts", target_is_directory=True)
        with read_only(state / "gx.db") as original, closing(sqlite3.connect(target / "gx.db")) as conn:
            original.backup(conn)
            conn.row_factory = sqlite3.Row
            result, page = self.export(conn, rid, target)
        final = result["final_decision"]
        self.assertEqual(final["rendered"]["rationale"], RAW)
        self.assertEqual(final["used_endpoints"][0]["reading"]["display"], "49/164 (0.299)")
        self.assertIn("历史措辞无法精确还原", final["render_note"])
        self.assertIn(final["render_note"], page)

    def test_resume_a_legacy_4_scientific_run(self):
        deployment = self.directory / "installed"
        data = self.historical(LEGACY, paused=True, deployment=deployment)
        state, rid = Path(data["state"]), data["run_id"]
        with read_only(state/"gx.db") as conn:
            self.assertEqual(conn.execute("SELECT status FROM runs WHERE run_id=?", (rid,)).fetchone()[0], "PAUSED")
        for package in ("gx_core", "adapters"):
            dest = deployment / "gx-h" / package
            shutil.rmtree(dest)
            shutil.copytree(PRODUCT/"gx-h"/package, dest)
        resumed = subprocess.run([sys.executable, "-B", str(deployment/"bin/gx-p0"), "resume", "--state", str(state),
                        "--timeout", "0.000001"], cwd=deployment, env={**os.environ, "GX_CODEX_OFFLINE":"1"},
                       text=True, capture_output=True)
        # A deliberately expired driver observation timeout leaves the resumed run active.
        self.assertIn(resumed.returncode, (0, 75), resumed.stdout + resumed.stderr)
        with read_only(state/"gx.db") as conn:
            self.assertEqual(conn.execute("SELECT status FROM runs WHERE run_id=?", (rid,)).fetchone()[0], "ACTIVE")
            self.assertEqual(v621_policy.pinned(conn, rid), "gx.evidence/6.2.4")
            self.assertTrue(v621_policy.science_execution(conn, rid))

    def test_new_decision_and_signed_module_pin_their_renderer(self):
        data = record(self.directory)
        with read_only(Path(data["state"]) / "gx.db") as conn:
            decision = json.loads(conn.execute("SELECT receipt_json FROM v6_decisions WHERE decision_ref=?",
                                               (data["decision"],)).fetchone()[0])
            module = json.loads(conn.execute("SELECT payload_json FROM events WHERE kind='v62.module.reported'"
                                " AND json_extract(payload_json,'$.report_ref')=?", (data["report"],)).fetchone()[0])
            source = ArtifactService(conn).read_json(data["report"])
            result, page = self.export(conn, data["run_id"], Path(data["state"]))
        for receipt in (decision, module, source, result["final_decision"]):
            self.assertEqual(receipt["render_version"], v621_metrics.ATOMIC_TEMPLATE)
        self.assertIn(RATIO, page)


if __name__ == "__main__":
    unittest.main()
