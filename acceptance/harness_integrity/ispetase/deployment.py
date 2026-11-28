"""Export the selected product for the industrial study, with its own state and plugin index."""
import argparse
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[3]
TREES = ("gx-h", "bin", "release-assets")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


def export(study, ref):
    sha = git("rev-parse", "--verify", ref + "^{commit}")
    pins = {tree: git("rev-parse", sha + ":" + tree) for tree in TREES}
    release = study / "deployment"
    record = {"commit": sha, "trees_at_export": pins}
    if release.exists():
        if json.loads((release / "product.json").read_bytes()) != record:
            raise ValueError("This study already has its frozen release")
        return release
    study.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=study) as tmp:
        target = Path(tmp) / "release"
        target.mkdir()
        with tempfile.TemporaryFile() as out:
            subprocess.run(["git", "-C", str(ROOT), "archive", sha, *TREES], stdout=out, check=True)
            out.seek(0)
            with tarfile.open(fileobj=out) as archive:
                archive.extractall(target, filter="data")
        for name in (".venv", "vendor"):
            (target / name).symlink_to((ROOT / name).resolve(strict=True), target_is_directory=True)
        (target / "product.json").write_text(json.dumps(record, indent=2) + "\n")
        target.rename(release)
    return release


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("study", type=Path)
    cli.add_argument("ref")
    args = cli.parse_args()
    print(export(args.study.resolve(), args.ref))
