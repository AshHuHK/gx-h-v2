"""Run a live phase of the registered blind study with this release's Codex."""
import argparse
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "gx-h"))
from gx_core.p0 import codex_runtime


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("probe", "trial", "judge"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    if options.phase == "judge":
        program = HERE / "score.py"
        arguments = [*options.arguments, "judge"]
    else:
        program = HERE / (options.phase + ".py")
        arguments = options.arguments

    # The registered program captures this variable at import. Its native children inherit it.
    environment = dict(os.environ, GX_P0_CODEX=codex_runtime.resolve_text())
    os.execve(sys.executable, [sys.executable, "-B", str(program), *arguments], environment)


if __name__ == "__main__":
    main()
