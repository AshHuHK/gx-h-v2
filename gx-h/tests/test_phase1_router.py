"""Exercise the workspace router in two fake local releases. Never run an installed CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROUTER = Path(__file__).resolve().parents[2] / "scripts" / "route_workspace.py"
MARKER = ".gx-native-state.json"
STUB = '''import json, sys
from pathlib import Path
command, flag, state, *args = sys.argv[1:]
assert flag == "--state"
runs = json.loads((Path(state) / "gx.db").read_text())
if "--run-id" in args and args[args.index("--run-id") + 1] not in runs:
    raise SystemExit(43)
print(json.dumps([Path(__file__).parents[1].name, command, state, args]))
'''


class WorkspaceRouter(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old, self.new = self.tmp / "old", self.tmp / "new"
        self.shared, self.single = self.tmp / "shared", self.tmp / "single"
        for root, state, runs in ((self.old, self.shared, ["a", "b"]), (self.new, self.single, ["c"])):
            cfg = root / "gx-h/config"
            cfg.mkdir(parents=True)
            (cfg / "native_release.json").write_text(json.dumps(dict(schema="gx.native_release/1",
                release_id="gx-h-native-v1", source_mode="codex_native_events_v1", source_root=".")))
            entry = root / "bin/gx-p0"
            entry.parent.mkdir()
            entry.write_text(f"#!{sys.executable} -I\n" + STUB)
            entry.chmod(0o700)
            state.mkdir()
            (state / "gx.db").write_text(json.dumps(runs))
            (state / MARKER).write_text(json.dumps(dict(schema="gx.native_release_state/1",
                release_id="gx-h-native-v1", source_root=str(root / "gx-h"), state_root=str(state),
                contract_sha256="a" * 64)))

    def invoke(self, state, *args, releases=None, code=0, env=None):
        cmd = [sys.executable, "-I", "-B", str(ROUTER)]
        for root in (self.new, self.old) if releases is None else releases:
            cmd.extend(("--release", str(root)))
        cmd.extend(("--state", str(state), *args))
        result = subprocess.run(cmd, cwd=self.tmp, env={"HOME": str(self.tmp), **(env or {})},
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            self.assertEqual(result.stdout, "")
        else:
            return json.loads(result.stdout)

    def test_two_old_runs_and_one_new_keep_owners_and_forward_argv_without_a_shell(self):
        for state, owner, rid in ((self.shared, "old", "a"), (self.shared, "old", "b"), (self.single, "new", "c")):
            for command, extra in (("message", ["--text", "A $(echo TEST) & B", "--message-id", "id1"]),
                                   ("stop", []), ("resume", ["--timeout", "1"]),
                                   ("operator", ["pause"]), ("run", [])):
                args = [*extra, "--run-id", rid]
                self.assertEqual(self.invoke(state, command, *args), [owner, command, str(state), args])
        self.assertEqual(self.invoke(self.shared, "run"), ["old", "run", str(self.shared), []])
        # The release owns the Run lookup. Its refusal propagates, with no retry in another release.
        self.invoke(self.single, "resume", "--run-id", "a", code=43)

    def test_no_untrusted_root_duplicate_root_or_state_override(self):
        self.invoke(self.shared, "stop", releases=[self.new], code=2)
        self.invoke(self.shared, "stop", releases=[self.old, self.old], code=2)
        self.invoke(self.shared, "--state", str(self.single), "run", code=2)
        self.invoke("", "run", code=2)
        self.invoke(self.shared, "start", code=2)
        self.invoke(self.shared, "stop", "--run-id=a", "--run-id", "b", code=2)
        self.invoke(self.shared, "stop", "--run-id=a", "--run=b", code=2)
        self.invoke(self.shared, "stop", env={"GX_DB": str(self.single / "gx.db")}, code=2)
        for option in ("--s", "--st", "--sta", "--stat", "--state", "--state-dir", "--path", "--release"):
            with self.subTest(option=option):
                self.invoke(self.shared, "run", option + "=" + str(self.single), code=2)

    def test_marker_must_exist_be_unambiguous_and_pin_this_workspace(self):
        marker = self.shared / MARKER
        original = json.loads(marker.read_text())
        for patch in (dict(release_id="old"), dict(schema="unknown"), dict(extra="field"),
                      dict(contract_sha256="g" * 64), dict(state_root=str(self.single)),
                      dict(source_root=str(self.old / "gx-h/../gx-h"))):
            marker.write_text(json.dumps({**original, **patch}))
            self.invoke(self.shared, "run", code=2)
        marker.write_text('{"release_id":"wrong",' + json.dumps(original)[1:])
        self.invoke(self.shared, "run", code=2)
        marker.unlink()
        self.invoke(self.shared, "run", code=2)

    def test_missing_database_or_entry_and_wrong_release_descriptor_do_not_fall_back(self):
        for path in (self.shared / "gx.db", self.old / "bin/gx-p0"):
            saved = path.rename(path.with_suffix(".saved"))
            self.invoke(self.shared, "resume", code=2)
            saved.rename(path)
        descriptor = self.old / "gx-h/config/native_release.json"
        descriptor.write_text(json.dumps({**json.loads(descriptor.read_text()), "release_id": "other"}))
        self.invoke(self.shared, "resume", code=2)

    def test_symlinked_state_files_release_and_launcher_are_rejected(self):
        for path in (self.shared / MARKER, self.shared / "gx.db", self.old / "bin/gx-p0",
                     self.old / "bin", self.old / "gx-h", self.old, self.shared):
            with self.subTest(path=path):
                real = path.rename(path.with_name(path.name + "-copy"))
                path.symlink_to(real)
                self.invoke(self.shared, "stop", code=2)
                path.unlink()
                real.rename(path)
