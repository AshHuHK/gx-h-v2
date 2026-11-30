"""Do the pins describe the packages, and is the tree they describe clean?

Two gates that no existing layer provides, found the hard way on 2026-11-30 in two trees at
once. ``package_digest`` reads every regular file in a package -- ``read_package``'s own
docstring says it preserves each one -- so a stray ``__pycache__/*.pyc`` enters the digest.
Anything that lets CPython process a plugin's ``.py`` leaves one: not only an import, which is
the obvious case, but ``py_compile.compile``, which is a syntax check and does not look like
loading code. That is the one that caught me.

What makes it dangerous is which layer notices. ``plugin verify`` compares the installed
package against the recorded digest, so against a polluted tree where the pin was written
from the same pollution it stays green. The sibling tree found it only when ``gx-p0 start``
refused a Run with "package digest mismatch", because a release copy carries no
``__pycache__``; I found it only by counting ``.pyc`` by hand before committing. So the class
is invisible to every gate that exists, in both directions, which is why it is a test here
rather than a note somewhere.

The attribution that makes this more than a coincidence: of the three packages edited that
day, the two whose job scripts were compiled moved their digests and the one that was never
compiled did not. Without that control, "the digest changed" has several candidate causes and
the edit itself is the obvious suspect.

Both cases are checked, because a guard that only ever passes protects nothing: the installed
tree must be clean and its pins must reproduce, and a planted ``.pyc`` in a copy must move the
digest and be reported.
"""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
INSTALLED = ROOT / "gx-h/plugins/installed"
PINS = ROOT / "gx-h/config/workflow_packages.json"

sys.path.insert(0, str(ROOT / "gx-h"))
from gx_core.plugins.catalog import package_digest  # noqa: E402


def bytecode_under(root):
    """Every compiled artefact in the tree, by the two shapes CPython leaves."""
    return sorted([str(path.relative_to(root)) for path in root.rglob("*.pyc")]
                  + [str(path.relative_to(root)) for path in root.rglob("__pycache__")
                     if path.is_dir()])


class PinIntegrity(unittest.TestCase):
    def test_no_bytecode_is_installed_beside_a_plugin(self):
        """A .pyc here enters the digest, and no other layer reports it."""
        found = bytecode_under(INSTALLED)
        self.assertEqual(found, [], {
            "found": found,
            "why": "package_digest reads every regular file, so these are inside the digest "
                   "of whichever package holds them. plugin verify stays green when the pin "
                   "was computed from the same pollution; gx-p0 start then refuses the Run "
                   "against a clean release copy.",
            "remedy": "find gx-h/plugins/installed -name __pycache__ -prune -exec rm -rf {} + "
                      "and recompute the pins. To inspect a job script without producing "
                      "this, parse it rather than letting CPython process it: ast.parse "
                      "writes nothing, while import and py_compile.compile both do."})

    def test_every_pin_reproduces_from_its_package(self):
        """The recorded digest is the digest of the bytes on disk."""
        document = json.loads(PINS.read_text(encoding="utf-8"))
        pinned = {row["path"]: row["sha256"] for row in document["plugins"]}
        self.assertTrue(pinned, "workflow_packages.json pins no packages")
        drifted = {}
        for path, recorded in sorted(pinned.items()):
            package = INSTALLED / path
            if not package.is_dir():
                drifted[path] = "pinned but not installed"
                continue
            observed = package_digest(package)
            if observed != recorded:
                drifted[path] = {"pinned": recorded, "observed": observed}
        self.assertEqual(drifted, {}, drifted)

    def test_every_installed_package_is_pinned(self):
        """The other direction: an installed package nothing pins is not selectable."""
        document = json.loads(PINS.read_text(encoding="utf-8"))
        pinned = {row["path"] for row in document["plugins"]}
        installed = {f"{plugin.name}/{version.name}"
                     for plugin in INSTALLED.iterdir() if plugin.is_dir()
                     for version in plugin.iterdir() if version.is_dir()}
        self.assertEqual(sorted(installed - pinned), [], "installed but unpinned")
        self.assertEqual(sorted(pinned - installed), [], "pinned but not installed")

    def test_a_planted_pyc_moves_the_digest_and_is_reported(self):
        """The other direction for the first gate, so it cannot pass by being toothless.

        Done in a copy. Planting one in the real tree would be the defect this test exists
        to refuse, and a test that leaves the tree it guards in the state it forbids is worse
        than no test.
        """
        document = json.loads(PINS.read_text(encoding="utf-8"))
        sample = sorted(row["path"] for row in document["plugins"])[0]
        with tempfile.TemporaryDirectory() as scratch:
            copy = Path(scratch) / "installed" / sample
            shutil.copytree(INSTALLED / sample, copy)
            self.assertEqual(bytecode_under(copy.parent), [], "the copy started polluted")
            clean = package_digest(copy)
            self.assertEqual(clean, {row["path"]: row["sha256"]
                                     for row in document["plugins"]}[sample],
                             "a plain copy of a package must carry its pinned digest")

            cache = copy / "__pycache__"
            cache.mkdir()
            (cache / "planted.cpython-311.pyc").write_bytes(b"\x00\x0c\x0d\x0a" * 8)
            self.assertNotEqual(package_digest(copy), clean,
                                "a planted .pyc did not move the digest, so the first gate "
                                "is guarding something that does not matter")
            # Matched by suffix rather than against a literal list: bytecode_under reports
            # paths relative to the root it is given, so a literal expectation encodes how
            # deep the copy happens to sit and fails on the layout rather than on the defect.
            # That is how this assertion was first written, and it failed while the scanner
            # was right.
            reported = bytecode_under(copy.parent)
            self.assertTrue(any(name.endswith("planted.cpython-311.pyc") for name in reported),
                            {"reported": reported,
                             "why": "the scanner did not report a planted .pyc"})
            self.assertTrue(any(name.endswith("__pycache__") for name in reported),
                            {"reported": reported,
                             "why": "the scanner did not report the directory holding it"})


if __name__ == "__main__":
    unittest.main()
