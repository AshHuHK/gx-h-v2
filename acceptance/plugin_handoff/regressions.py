"""Offline release controls for registered handoff declarations and evaluated structures."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
HOST_TESTS = ["test_registered_handoff_purposes", "test_declared_science_settlement", "test_sourced_record_counts",
              "test_consumer_release_routes", "test_handoff_declaration_admission", "test_closure_target_scope"]
WORKER_TESTS = ["test_cofold_output_correspondence"]


def main():
    env = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": os.pathsep.join(map(str, (ROOT, ROOT / "gx-h", ROOT / "gx-h/tests")))}
    # Execute the real coordinate readers/writers in a scientific environment.
    # All model calls in these controls terminate at a CPU test double.
    conda = env.get("GX_CONDA_ROOT")
    if not conda and env.get("GX_ASH_PROJ_ROOT"):
        conda = Path(env["GX_ASH_PROJ_ROOT"]) / "conda/envs"
    worker_python = Path(conda) / "gx-protenix/bin/python" if conda else Path(sys.executable)
    status = 0
    # The Boltz preflight uses both the host's schema validator and the YAML reader.
    # A release venv can omit PyYAML while its base interpreter has the reader.
    parser_python = sys.executable if importlib.util.find_spec("yaml") else sys._base_executable
    for python, modules in [(sys.executable, HOST_TESTS), (parser_python, ["test_declared_consumer_preflight"]),
                            (worker_python, WORKER_TESTS)]:
        for module in modules:
            result = subprocess.run([python, "-B", "-m", "unittest", "-v", "tests." + module], cwd=ROOT, env=env)
            status = status or result.returncode
    return status


if __name__ == "__main__":
    sys.exit(main())
