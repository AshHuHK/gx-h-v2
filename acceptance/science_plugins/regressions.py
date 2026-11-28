"""Run the science-plugin cases with this release's own source, Python and offline host.

Separate from the three locked suites so their denominators stay comparable: the
historical, harness and engineering runners collect only their own directories.

These cases install a plugin into a copy of this release and run real Jobs, so they need
the station's scientific mounts. Set GX_ASH_PROJ_ROOT; a case that cannot resolve a mount
or its control material skips with the reason rather than passing silently.
"""
import os
from pathlib import Path
import subprocess
import sys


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
    return subprocess.call([sys.executable, "-B", "-m", "unittest", "-v", *modules],
                           cwd=root, env=env)


if __name__ == "__main__":
    sys.exit(main())
