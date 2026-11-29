"""No code path may start Codex from a machine-wide install.

The PI's requirement: GX starts only its own vendored package. A single resolver enforces
that at run time, but a resolver is only as good as the number of places that use it, and
the migration to it was incomplete once already. Two sites kept the old
``shutil.which("codex")`` shape and went on resolving through PATH: the failure showed up as
a test whose local peer saw no requests at all, because the station refused the server that
PATH had produced. Nothing said "PATH".

So this scans for the shape instead of trusting that it is gone.

Read by AST, not by text. A text scan matches its own pattern string, matches the word
inside a docstring that explains the rule, and misses `getattr(shutil, "which")`. The AST
walk looks at call nodes.

Both directions, because a scanner that never fires is indistinguishable from a clean tree:
``test_the_scanner_catches_a_planted_violation`` plants each shape in a temporary file and
requires the scanner to report it.

Inventory is exempt by name, not by accident: ``examples/p01_inventory.py`` reports what is
installed machine-wide as an observation about the host, beside what GX would actually
start. Observing the global install is allowed; starting it is not.

The archived three-arm study registered its original source bytes. Its live launcher sets
the release executable before the archived scripts import the common module.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("acceptance", "gx-h/gx_core", "gx-h/examples", "bin")
# Allowed to ask what is installed machine-wide, because it reports that as a host fact.
OBSERVERS = {"gx-h/examples/p01_inventory.py"}
# The owner itself, which documents the rule and names the thing it refuses to do.
OWNER = {"gx-h/gx_core/p0/codex_runtime.py"}
FROZEN_BLIND_COMMON = "acceptance/harness_refactor/blind/common.py"
FROZEN_BLIND_SHA256 = "46ad35c75c38ad725f2e64194cc11eb8ff8f1b7595c23568b419f5c86fbd691d"


def _is_which_codex(node: ast.Call) -> bool:
    """shutil.which("codex") or which("codex"), with the literal name, in any spelling."""
    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
    if name != "which":
        return False
    for argument in node.args:
        if isinstance(argument, ast.Constant) and argument.value == "codex":
            return True
        # which(os.environ.get("GX_P0_CODEX", "codex")) and which(X or "codex") both end in a
        # PATH lookup of the bare name when the selection is absent.
        for inner in ast.walk(argument):
            if isinstance(inner, ast.Constant) and inner.value == "codex":
                return True
    return False


def _is_bare_fallback(node: ast.BoolOp) -> bool:
    """`os.environ.get("GX_P0_CODEX") or "codex"` — the OS resolves the bare name.

    Narrowed to require the operator's selection on the other side. Flagging every
    `X or "codex"` caught `bucket = snapshot.get("limitId") or "codex"` in activity.py, which
    is a rate-limit bucket name and has nothing to do with starting a binary. A scanner that
    cries wolf gets an exemption list, and an exemption list is where the real violation
    eventually hides, so the criterion is narrowed instead of the file being excused.
    """
    if not isinstance(node.op, ast.Or):
        return False
    if not any(isinstance(value, ast.Constant) and value.value == "codex"
               for value in node.values):
        return False
    return any(isinstance(inner, ast.Constant) and inner.value == "GX_P0_CODEX"
               for value in node.values for inner in ast.walk(value))


def violations(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_which_codex(node):
            found.append((getattr(node, "lineno", 0), "resolves 'codex' through PATH"))
        elif isinstance(node, ast.BoolOp) and _is_bare_fallback(node):
            found.append((getattr(node, "lineno", 0), "falls back to the bare name 'codex'"))
    return found


def scan(root: Path, *, exempt: set[str]) -> dict[str, list[tuple[int, str]]]:
    out: dict[str, list[tuple[int, str]]] = {}
    for prefix in SCANNED:
        base = root / prefix
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            if relative in exempt or "__pycache__" in relative:
                continue
            if (relative == FROZEN_BLIND_COMMON
                    and hashlib.sha256(path.read_bytes()).hexdigest() == FROZEN_BLIND_SHA256):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            hits = violations(tree)
            if hits:
                out[relative] = hits
    return out


class NoGlobalCodex(unittest.TestCase):
    def test_no_site_resolves_codex_through_path(self):
        found = scan(ROOT, exempt=OBSERVERS | OWNER)
        self.assertEqual(found, {}, "These start Codex from whatever PATH offers, which is "
                                    "shared state GX does not own. Use "
                                    "gx_core.p0.codex_runtime.resolve() or resolve_text(): "
                                    f"{found}")

    def test_the_scanner_catches_a_planted_violation(self):
        """Each shape, planted, must be reported. A silent scanner protects nothing."""
        shapes = [
            'import shutil\nbinary = shutil.which("codex")\n',
            'from shutil import which\nbinary = which("codex")\n',
            'import os\nbinary = os.environ.get("GX_P0_CODEX") or "codex"\n',
            'import os, shutil\nbinary = shutil.which(os.environ.get("GX_P0_CODEX", "codex"))\n',
        ]
        for source in shapes:
            with self.subTest(source=source.splitlines()[-1]):
                self.assertTrue(violations(ast.parse(source)),
                                f"the scanner did not flag: {source!r}")

    def test_the_scanner_passes_the_delegating_shape(self):
        """The other direction: correct code must not be flagged, or the rule gets ignored."""
        clean = ('from gx_core.p0 import codex_runtime\n'
                 'binary = codex_runtime.resolve_text()\n')
        self.assertEqual(violations(ast.parse(clean)), [])

    def test_the_exempt_observer_really_only_observes(self):
        """p01_inventory may ask PATH, but it must also report what GX would start.

        Exempting a file is how an exemption quietly becomes a hole, so the exemption is
        tied to the file still doing the thing it was exempted for.
        """
        present = [(relative, ROOT / relative) for relative in OBSERVERS if (ROOT / relative).is_file()]
        if not present:
            self.skipTest("exempt observer examples are not shipped in the slim release")
        for relative, path in present:
            source = path.read_text(encoding="utf-8")
            self.assertIn("codex_runtime", source,
                          f"{relative} is exempt from the PATH rule because it reports the "
                          "host's install as an observation; it must also report what GX "
                          "would actually start, or the exemption is just a hole")

    def test_archived_study_exception_matches_only_the_registered_bytes(self):
        original = ROOT / FROZEN_BLIND_COMMON
        registration = json.loads(original.with_name("preregistration.json").read_bytes())
        self.assertEqual(registration["study_software"]["common.py"], FROZEN_BLIND_SHA256)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            copy = root / FROZEN_BLIND_COMMON
            copy.parent.mkdir(parents=True)
            copy.write_bytes(original.read_bytes())
            self.assertEqual(scan(root, exempt=set()), {})
            with copy.open("ab") as changed:
                changed.write(b"\n")
            self.assertIn(FROZEN_BLIND_COMMON, scan(root, exempt=set()))

    def test_archived_study_live_phases_bind_the_release_before_import(self):
        from acceptance.harness_refactor.blind import launch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            installed = root / "release" / launch.codex_runtime.BUNDLED_BINARY
            external = root / "host" / "codex"
            version = launch.codex_runtime.profiles.CODEX_VERSION
            version_script = f"#!/bin/sh\necho 'codex-cli {version}'\n"
            external.parent.mkdir()
            external.write_text(version_script)
            external.chmod(0o755)
            self.enterContext(patch.dict(os.environ, {
                "GX_P0_CODEX": str(external), "PATH": str(external.parent),
            }))
            self.enterContext(patch.object(
                launch.codex_runtime, "_release_root", return_value=root / "release",
            ))
            execute = self.enterContext(patch.object(launch.os, "execve"))
            with self.assertRaises(launch.codex_runtime.CodexRuntimeUnavailable):
                launch.main(["probe", "workspace"])
            execute.assert_not_called()

            installed.parent.mkdir(parents=True)
            installed.write_text(version_script)
            installed.chmod(0o755)
            entries = [
                (["probe", "workspace"], "probe.py", ["workspace"]),
                (["trial", "workspace", "stock", "--candidate", "revision"], "trial.py",
                 ["workspace", "stock", "--candidate", "revision"]),
                (["judge", "workspace"], "score.py", ["workspace", "judge"]),
            ]
            for args, program, forwarded in entries:
                with self.subTest(phase=args[0]):
                    launch.main(args)
                    binary, command, env = execute.call_args.args
                    self.assertEqual(binary, sys.executable)
                    self.assertEqual(command, [binary, "-B", str(launch.HERE / program), *forwarded])
                    captured = subprocess.check_output(
                        [binary, "-B", "-c", "import common; print(common.BINARY)"],
                        cwd=launch.HERE, env=env, text=True,
                    )
                    self.assertEqual(captured.strip(), str(installed))


if __name__ == "__main__":
    unittest.main()
