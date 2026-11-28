"""Exercise the public field launcher and GX research CLI without starting a model."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_integrity.ispetase import launch
from gx_core.p0 import cli


class IsPETaseLauncher(unittest.TestCase):
    def setUp(self):
        self.study = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.study / "state"

    def launch(self, *flags):
        def research(args, *, cwd):
            self.assertEqual(cwd, launch.ROOT)
            result = subprocess.run(
                [sys.executable, "-B", str(cwd / "bin/gx-p0"), *args[args.index("research"):]],
                env={**os.environ, "GX_CODEX_OFFLINE": "1"}, capture_output=True, text=True, timeout=30,
            )
            print(result.stdout, end="")
            self.assertEqual(result.returncode, 75, result.stderr)
            return result.returncode

        command = ["launch.py", str(launch.ROOT), str(self.study), *flags]
        with patch.object(sys, "path", list(sys.path)), patch.object(sys, "argv", command), \
                patch.object(launch.subprocess, "call", side_effect=research), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                launch.main()
            except SystemExit as result:
                self.assertEqual(result.code, 75, output.getvalue())
        return json.loads(output.getvalue())

    def test_create_then_resume_original_goal(self):
        first = self.launch("--timeout", "1")
        resumed = self.launch("--timeout", "1")
        self.assertEqual((first["invocation"]["action"], resumed["invocation"]["action"]), ("start", "resume"))
        self.assertEqual(first["run_id"], resumed["run_id"])
        self.assertEqual(self.launch("--stage-only"), {"existing_run": first["run_id"]})
        self.assertEqual(resumed["invocation"]["added"], {"jobs": 0, "host_turns": 0})
        with contextlib.closing(sqlite3.connect(self.state / "gx.db")) as conn:
            self.assertEqual(conn.execute("SELECT run_key FROM p0_workspace_runs").fetchall(), [(launch.RUN_KEY,)])
            sources = conn.execute("""SELECT subject_id, json_extract(payload_json, '$.sha256'),
                    json_extract(payload_json, '$.acquisition.source_identity.revision.status')
                FROM events WHERE kind='v6.observation.added' ORDER BY subject_id""").fetchall()
        manifest = json.loads((launch.HERE / "materials.json").read_bytes())
        self.assertEqual(sources, sorted((f"wwPDB:{item['entry']}/revision/{item['revision']}",
                                          item["sha256"], "verified") for item in manifest["coordinate_sources"]))

    def test_foreign_single_goal_is_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["start", "--state", str(self.state), "--run-key", "other-study",
                                       "--goal", "How many local weather observations are supplied?"]), 0)
        for flags in [("--stage-only",), ("--timeout", "1")]:
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "different study"):
                self.launch(*flags)
