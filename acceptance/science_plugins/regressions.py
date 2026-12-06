"""Run the science-plugin cases with this release's own source, Python and offline host.

Separate from the three locked suites so their denominators stay comparable: the
historical, harness and engineering runners collect only their own directories.

These cases install a plugin into a copy of this release and run real Jobs, so they need
the station's scientific mounts. Set GX_ASH_PROJ_ROOT; a case that cannot resolve a mount
or its control material skips with the reason rather than passing silently.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


def names(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from names(item)
        else:
            yield item.id()


def main():
    suite = Path(__file__).resolve().parent
    root = suite.parents[1]
    tests = sorted(suite.rglob("test_*.py"))
    if not tests:
        raise SystemExit("No science-plugin test modules found in this release.")
    modules = [path.relative_to(root).with_suffix("").as_posix().replace("/", ".") for path in tests]
    imports = [root, root / "gx-h", root / "gx-h/tests"]
    env = dict(os.environ, GX_CODEX_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, imports)))
    if not env.get("GX_ASH_PROJ_ROOT"):
        print("GX_ASH_PROJ_ROOT is not set: the scientific mounts cannot resolve and every "
              "case that needs one will skip.", file=sys.stderr)

    # One process per module, deliberately. Each of these cases installs the plugin into its
    # own copy of this release and puts that copy on sys.path, and the copies differ: one
    # excludes the package to force a cold install, another lists a method family in the
    # station policy. In a shared process the first import of gx_core wins and every later
    # module silently runs against the first module's tree, which showed up as a release
    # descriptor from the wrong temporary directory rather than as a wrong answer.
    gate = json.loads((root / "acceptance/station_release_gate.json").read_bytes())
    replacements = gate["suites"]["science_plugins"].get("superseded_tests", {})
    sys.path[:0] = list(map(str, imports))
    worst = 0
    for module in modules:
        print(f"=== {module}", flush=True)
        cases = [module]
        if any(key.startswith(module + ".") for key in replacements):
            discovered = names(unittest.defaultTestLoader.loadTestsFromName(module))
            cases = [active for name in discovered for active in replacements.get(name, [name])]
        code = subprocess.call([sys.executable, "-B", "-m", "unittest", "-v", *cases],
                               cwd=root, env=env)
        worst = worst or code
    return worst


if __name__ == "__main__":
    sys.exit(main())
