"""An out-of-release writer must not install a schema or acquire controller ownership."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core import native_release
from gx_core.p0 import cli, schema
from gx_core.persistence import store


class WriterOwnership(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.marker = self.directory / native_release.STATE_MARKER
        self.db = self.directory / "gx.db"

    def test_commands_cannot_enter_a_different_owners_database(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE p0_operator_messages(id INTEGER)")
        marker = native_release._marker_for(self.directory)
        marker["source_root"] = str(self.directory / "other")
        self.marker.write_text(json.dumps(marker))
        for command in ("operator", "message", "stop"):
            args = SimpleNamespace(command=command, state=self.directory, text="local",
                action=None, successor=None, successor_config=None, attachment=[], material_ref=[], queue_only=True)
            with self.subTest(command=command), patch.object(schema, "install") as install, \
                    patch.object(sqlite3, "connect") as connect:
                with self.assertRaises(native_release.ReleaseStateError):
                    cli.execute(args)
                install.assert_not_called()
                connect.assert_not_called()

    def test_valid_writer_can_queue_while_controller_owns_lock(self):
        with native_release.native_state(self.directory):
            with closing(store.open_store(self.db)) as conn:
                schema.install(conn)
            with closing(cli.existing_db(self.directory, readonly=False)) as writer:
                self.assertEqual(writer.execute("SELECT count(*) FROM p0_operator_messages").fetchone()[0], 0)
            with self.assertRaises(native_release.ReleaseStateError):
                with native_release.native_state(self.directory):
                    self.fail("Two controllers")

    def test_unmarked_or_inconsistent_db_rejected(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE p0_operator_messages(id INTEGER)")
        for marker in (None, native_release._marker_for(self.directory)):
            if marker:
                self.marker.write_text(json.dumps(marker))
            with self.assertRaises(native_release.ReleaseStateError):
                cli.existing_db(self.directory, readonly=False)
