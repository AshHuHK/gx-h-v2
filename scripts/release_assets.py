#!/usr/bin/env python3
"""Materialize verified Codex and Cordis release inputs without network access."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "release-assets"
LOCK = json.loads((ASSETS / "lock.json").read_text())


def digest(path, algorithm="sha256"):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def checked(path, expected, algorithm="sha256"):
    if digest(path, algorithm) != expected:
        raise ValueError(f"{algorithm} mismatch for {path}")
    return path


def integrity_digest(integrity):
    algorithm, encoded = integrity.split("-", 1)
    return algorithm, base64.b64decode(encoded, validate=True).hex()


def cache_key(integrity):
    algorithm, value = integrity_digest(integrity)
    return Path("_cacache/content-v2") / algorithm / value[:2] / value[2:4] / value[4:]


def official_archive(supplied=None):
    pin = LOCK["linux_x64"]
    archive = Path(supplied) if supplied else ASSETS / pin["file"]
    if not supplied and not archive.is_file():
        cache = Path(os.environ.get("npm_config_cache", Path.home() / ".npm"))
        archive = cache / cache_key(pin["integrity"])
    if not archive.is_file():
        raise FileNotFoundError(f"Supply the official {pin['file']} using --codex-archive. See RELEASE.md.")
    algorithm, expected = integrity_digest(pin["integrity"])
    checked(archive, expected, algorithm)
    return checked(archive, pin["sha256"])


def local_destination(path):
    if not path.resolve().is_relative_to(ROOT):
        raise ValueError(f"Codex installation path leaves this release: {path}")
    return path


def install_tar(archive, destination):
    local_destination(destination)
    if destination.is_dir():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        tree = Path(stage) / "tree"
        tree.mkdir()
        with tarfile.open(archive) as source:
            source.extractall(tree, filter="data")
        tree.rename(destination)


def install_member(archive, name, destination, expected):
    local_destination(destination)
    if destination.is_file():
        return checked(destination, expected)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        staged = Path(stage) / destination.name
        with tarfile.open(archive) as source, source.extractfile(name) as stream, staged.open("wb") as output:
            shutil.copyfileobj(stream, output)
        checked(staged, expected).replace(destination)
    return destination


def verify_source(tree, archive):
    count = 0
    with tarfile.open(archive, "r|gz") as source:
        if source.pax_headers.get("comment") != LOCK["source"]["commit"]:
            raise ValueError("Codex git-archive commit differs from the release lock")
        for member in source:
            path = tree / member.name
            if member.issym():
                if path.readlink().as_posix() != member.linkname:
                    raise ValueError(f"Codex source symlink differs: {member.name}")
                count += 1
            elif member.isfile():
                with source.extractfile(member) as stream:
                    checked(path, hashlib.file_digest(stream, "sha256").hexdigest())
                if bool(member.mode & 0o111) != bool(path.stat().st_mode & 0o111):
                    raise ValueError(f"Codex source executable mode differs: {member.name}")
                count += 1
    checked(tree / "LICENSE", LOCK["source"]["license_sha256"])
    checked(tree / "NOTICE", LOCK["source"]["notice_sha256"])
    checked(ASSETS / "licenses/codex/LICENSE", LOCK["source"]["license_sha256"])
    checked(ASSETS / "licenses/codex/NOTICE", LOCK["source"]["notice_sha256"])
    return count


def verify_schema(tree):
    pin = LOCK["experimental_schema"]
    manifest = checked(ROOT / pin["manifest"], pin["manifest_sha256"])
    files = set()
    for line in manifest.read_text().splitlines():
        expected, name = line.split("  ", 1)
        checked(tree / name, expected)
        files.add(name)
    actual = {p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()}
    if actual != files or len(files) != pin["files"]:
        raise ValueError("Experimental protocol file set differs from the release lock")
    return len(files)


def install_codex(supplied, *, runtime_only=False):
    source, schema = LOCK["source"], LOCK["experimental_schema"]
    source_archive = checked(ASSETS / source["file"], source["sha256"])
    native_archive = official_archive(supplied)
    tree = local_destination(ROOT / "vendor/codex")
    catalog = local_destination(tree / source["model_catalog"])
    report = {}
    if runtime_only:
        install_member(source_archive, source["model_catalog"], catalog, source["model_catalog_sha256"])
    else:
        # A runtime-only install already owns the catalog. Complete that tree without
        # disturbing its active catalog. Publish LICENSE last so an interrupted upgrade retries.
        if tree.is_dir() and not (tree / "LICENSE").exists():
            install_member(source_archive, source["model_catalog"], catalog, source["model_catalog_sha256"])
            with tarfile.open(source_archive) as upstream:
                members = (m for m in upstream if m.name not in ("LICENSE", source["model_catalog"]))
                upstream.extractall(tree, members=members, filter="data")
            install_member(source_archive, "LICENSE", tree / "LICENSE", source["license_sha256"])
        else:
            install_tar(source_archive, tree)
        schemas = ROOT / "generated/codex-schema"
        schema_archive = checked(ASSETS / schema["file"], schema["sha256"])
        install_tar(schema_archive, schemas)
        report["source_files"] = verify_source(tree, source_archive)
        report["experimental_schema_files"] = verify_schema(schemas)
        checked(catalog, source["model_catalog_sha256"])
    runtime = ROOT / "vendor/codex-runtime"
    install_tar(native_archive, runtime)
    pin = LOCK["linux_x64"]
    binary = checked(local_destination(runtime / "package" / pin["binary"]), pin["binary_sha256"])
    if not os.access(binary, os.X_OK):
        raise ValueError("Bundled Codex is missing its executable bit")
    return {**report, "codex_version": LOCK["codex_version"], "source_commit": source["commit"],
            "official_codex": str(binary), "binary_sha256": pin["binary_sha256"],
            "model_catalog": str(catalog), "model_catalog_sha256": source["model_catalog_sha256"]}


def install_cordis(*, manifest=None, archives=None, env=None, npm="npm"):
    manifest = manifest or ROOT / LOCK["cordis_lock"]
    archives = archives or ASSETS / "npm"
    packages = {k: v for k, v in json.loads(manifest.read_text())["packages"].items() if k}
    with tempfile.TemporaryDirectory(dir=manifest.parent) as tmp:
        stage = Path(tmp)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(manifest.parent / name, stage / name)
        for pin in packages.values():
            archive = archives / pin["resolved"].rsplit("/", 1)[1]
            key = cache_key(pin["integrity"])
            algorithm, expected = integrity_digest(pin["integrity"])
            checked(archive, expected, algorithm)
            cached = stage / "cache" / key
            cached.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive, cached)
        target = manifest.parent / "node_modules"
        if not target.exists():
            subprocess.run([npm, "ci", "--offline", "--ignore-scripts", "--no-fund", "--no-audit",
                            "--cache", str(stage / "cache")], cwd=stage, check=True, stdout=subprocess.DEVNULL, env=env)
            (stage / "node_modules").rename(target)
    for path, pin in packages.items():
        installed = json.loads((manifest.parent / path / "package.json").read_text())
        if installed["version"] != pin["version"]:
            raise ValueError(f"{path} has {installed['version']}, expected {pin['version']}")
    return {path: pin["version"] for path, pin in packages.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=("runtime", "codex", "cordis", "all"), nargs="?", default="all",
                        help="runtime installs the official Codex package and its matching model catalog")
    parser.add_argument("--codex-archive", type=Path, help="local official Linux x64 npm tarball")
    args = parser.parse_args()
    report = {}
    if args.component in ("runtime", "codex", "all"):
        report["codex"] = install_codex(args.codex_archive, runtime_only=args.component == "runtime")
    if args.component in ("cordis", "all"):
        report["cordis"] = install_cordis()
    print(json.dumps(report, indent=2))
