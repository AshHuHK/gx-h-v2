#!/usr/bin/env bash
# Fetch only the locked tag. Every Git network operation inherits the package Clash route.
set -euo pipefail
dest="${1:-vendor/codex}"
package_root=$(cd "$(dirname "$0")/.." && pwd -P)
read -r repo_url tag expected < <(python3 -B - "$package_root/release-assets/lock.json" <<'LOCK'
import json
import sys
from pathlib import Path
source = json.loads(Path(sys.argv[1]).read_text())["source"]
if source["upstream"] != "https://github.com/openai/codex.git":
    raise SystemExit("Unexpected Codex upstream")
print(source["upstream"], source["tag"], source["commit"])
LOCK
)
if [[ -e "$dest" ]]; then
    echo "Destination exists: $dest" >&2
    exit 2
fi
mkdir -p "$(dirname "$dest")"
PYTHONPATH="$package_root/gx-h" python3 -B - "$tag" "$repo_url" "$dest" <<'PY'
import subprocess
import sys
from gx_core.p0.profiles import clash_env
tag, url, dest = sys.argv[1:]
env = clash_env()
subprocess.run(["git", "-c", "http.proxy=" + env["HTTPS_PROXY"], "clone", "--depth", "1",
                "--single-branch", "--branch", tag, "--no-checkout", url, dest], env=env, check=True)
PY
actual=$(git -C "$dest" rev-parse "refs/tags/$tag^{commit}")
if [[ "$actual" != "$expected" ]]; then
    echo "Pinned tag mismatch: expected $expected, observed $actual" >&2
    exit 3
fi
git -C "$dest" checkout --detach "$actual"
echo "Codex source baseline verified at $actual"
