#!/usr/bin/env python3
"""Dispatch an existing GX workspace to its trusted local release.

Example: python3 -I scripts/route_workspace.py --release /srv/old --release /srv/new
         --state /work/study message --run-id ID --text "Check the last reading"

The operator supplies trusted package roots and the launcher environment. The
owner's CLI remains responsible for Run selection, authorization, locking and
contract compatibility. This is a local routing check, not same-user isolation.
"""
import argparse
import json
import os
from pathlib import Path
import re


def explicit_path(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("a nonempty path is required")
    return Path(value)


def physical(path):
    path = path.expanduser().absolute()
    if ".." in path.parts or path.resolve(strict=True) != path:
        raise ValueError("choose a physical path without symlinks or '..'")
    return path


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate ownership field")
    return obj


def document(path):
    if not physical(path).is_file() or path.stat().st_size > 65536:
        raise ValueError("expected a regular ownership file up to 64 KiB")
    obj = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(obj, dict):
        raise ValueError("invalid ownership document")
    return obj


def owner_entry(state, releases):
    db = state / "gx.db"
    if not physical(db).is_file():
        raise ValueError("workspace has no existing database")
    for name in (".native.lock", "gx.db-shm", "gx.db-wal", "gx.db-journal"):
        if (state / name).is_symlink():
            raise ValueError("linked workspace state is unsupported")
    for key, target in (("GX_DB", db), ("GX_STATE_DIR", state)):
        if os.getenv(key) and Path(os.environ[key]).expanduser().absolute() != target:
            raise ValueError(f"{key} conflicts with the selected workspace")

    marker = document(state / ".gx-native-state.json")
    if (set(marker) != {"schema", "release_id", "state_root", "source_root", "contract_sha256"}
            or marker["schema"] != "gx.native_release_state/1" or marker["release_id"] != "gx-h-native-v1"
            or marker["state_root"] != str(state) or not isinstance(marker["contract_sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", marker["contract_sha256"])):
        raise ValueError("invalid workspace ownership marker")

    # Never convert a marker value into a path or execute it.
    roots = [physical(root) for root in releases]
    matches = [root for root in roots if str(root / "gx-h") == marker["source_root"]]
    if len(matches) != 1:
        raise ValueError("workspace must match exactly one trusted --release")
    root, = matches
    release = document(root / "gx-h/config/native_release.json")
    if (release.get("schema") != "gx.native_release/1" or release.get("release_id") != marker["release_id"]
            or release.get("source_root") != "." or release.get("source_mode") != "codex_native_events_v1"):
        raise ValueError("incompatible owner release descriptor")
    entry = physical(root / "bin/gx-p0")
    if not entry.is_file() or not os.access(entry, os.X_OK):
        raise ValueError("owner has no executable bin/gx-p0")
    return str(entry)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--release", type=explicit_path, required=True, action="append", help="Trusted repository root (repeatable)")
    parser.add_argument("--state", type=explicit_path, required=True, action="append")
    parser.add_argument("command", choices=("message", "stop", "resume", "operator", "run"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    opts = parser.parse_args()
    if len(opts.state) != 1:
        parser.error("choose one --state")
    flags = [arg.partition("=")[0] for arg in opts.args if arg.startswith("--")]
    # The downstream argparse accepts abbreviated long options such as --st.
    reserved = {"--path", "--release", "--db", "--cwd", "--workspace", "--root", "--source-root"}
    if any("--state".startswith(flag) or flag.startswith("--state-") or flag in reserved for flag in flags):
        parser.error("forwarded arguments may not override workspace or release")
    if flags.count("--run-id") > 1 or any("--run-id".startswith(f) and f != "--run-id" for f in flags):
        parser.error("use a single unabbreviated --run-id")
    try:
        state = physical(opts.state[0])
        entry = owner_entry(state, opts.release)
        os.execv(entry, [entry, opts.command, "--state", str(state), *opts.args])
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
