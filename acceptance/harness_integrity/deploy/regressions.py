"""Run the release's integrity cases with its own source, Python and offline host."""
import os
from pathlib import Path
import subprocess
import sys


def main():
    suite = Path(__file__).resolve().parents[1]
    root = suite.parents[1]
    tests = sorted(suite.rglob("test_*.py"))
    if not tests:
        raise SystemExit("No integrity test modules found in this release.")
    modules = [path.relative_to(root).with_suffix("").as_posix().replace("/", ".") for path in tests]
    imports = [root, root / "gx-h", root / "gx-h/tests", root / "acceptance/v62a"]
    env = dict(os.environ, GX_CODEX_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, imports)))
    return subprocess.call([sys.executable, "-B", "-m", "unittest", "-v", *modules], cwd=root, env=env)


if __name__ == "__main__":
    sys.exit(main())
