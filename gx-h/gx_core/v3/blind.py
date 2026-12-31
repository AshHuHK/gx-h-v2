"""Lazy physical OS blind-review isolation for GX v3 (instantiated ONLY when blind=True is requested)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import tempfile
from typing import Any, Mapping, Sequence

from ..errors import ScopeDenied
from ..v2.artifacts import ArtifactStore
from ..v2.store import strict_json_dumps
from .catalog import resolve_default_science_python


def _ensure_py_shim_dir(base_dir: Path, sci_py: str) -> str | None:
    """Create a minimal 2-symlink shim directory binding BOTH `python` and `python3` to exact `sci_py`."""
    try:
        sp = Path(sci_py)
        if not sp.is_file() or not os.access(str(sp), os.X_OK):
            return None
        shim = base_dir / ".gx_py_shim"
        shim.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(shim, 0o755)
        except OSError:
            pass
        for nm in ("python", "python3"):
            lnk = shim / nm
            if lnk.is_symlink() and os.readlink(lnk) == str(sp):
                continue
            tmp = shim / f".{nm}.{os.getpid()}"
            tmp.unlink(missing_ok=True)
            os.symlink(str(sp), str(tmp))
            os.replace(str(tmp), str(lnk))
        return str(shim)
    except Exception:
        return None


def _build_blind_path(root: Path | None = None) -> str:
    """Build a nobody-accessible PATH binding BOTH `python` and `python3` to the unified scientific Python."""
    bins: list[str] = []
    try:
        sci_py = resolve_default_science_python()
        if sci_py:
            if root is not None:
                shim = _ensure_py_shim_dir(root, sci_py)
                if shim:
                    bins.append(shim)
            cbin = Path(sci_py).parent
            if cbin.is_dir() and os.access(str(cbin), os.R_OK | os.X_OK):
                bins.append(str(cbin))
    except Exception:
        pass
    for d in ("/opt/conda/bin", "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        if d not in bins and os.path.isdir(d):
            bins.append(d)
    return os.pathsep.join(bins) or "/usr/local/bin:/usr/bin:/bin"


def _resolve_unprivileged_user() -> tuple[int, int, str]:
    for name in ("nobody", "nogroup"):
        try:
            pw = pwd.getpwnam(name)
            if pw.pw_uid != os.geteuid():
                return int(pw.pw_uid), int(pw.pw_gid), name
        except KeyError:
            continue
    return 65534, 65534, "uid65534"


def _ensure_traversable_root(blind_root: Path | None) -> Path:
    if blind_root is not None:
        root = Path(blind_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o711)
        return root
    root = Path(tempfile.mkdtemp(prefix="gx_v3_blind_"))
    os.chmod(root, 0o711)
    return root


class BlindSandbox:
    """Physical OS isolation for blind=True reviewer seats (uid drop + network unshare + de-identified RO bundle)."""

    def __init__(self, *, protected_paths: Sequence[Path], blind_root: Path | None = None, unshare_bin: str | None = None) -> None:
        self.protected_paths = [Path(p).resolve() for p in protected_paths]
        self._owns_root = blind_root is None
        self.root = _ensure_traversable_root(blind_root)
        self.unshare_bin = unshare_bin if unshare_bin is not None else shutil.which("unshare")
        self._seats: dict[str, dict[str, Any]] = {}
        self._sealed_by_seat: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}

    def provision(
        self,
        *,
        seat_id: str,
        run_id: str,
        artifacts: ArtifactStore,
        refs: Sequence[str],
        question: str,
    ) -> dict[str, Any]:
        if os.geteuid() != 0:
            raise ScopeDenied("blind=True requires root privileges to drop to isolated unprivileged UID (no silent downgrade)")
        if not self.unshare_bin or not os.access(self.unshare_bin, os.X_OK):
            raise ScopeDenied("blind=True requires executable 'unshare' for network isolation (no silent downgrade)")
        uid, gid, uname = _resolve_unprivileged_user()
        # Verify protected project paths are unreachable by the blind UID
        for pp in self.protected_paths:
            if pp.exists():
                cur = pp
                blocked = False
                while True:
                    mode = cur.stat().st_mode & 0o777
                    if (mode & 0o007) == 0 and cur.stat().st_uid != uid:
                        blocked = True
                        break
                    if cur.parent == cur:
                        break
                    cur = cur.parent
                if not blocked:
                    os.chmod(pp, 0o700)

        safe_id = "".join(c if c.isalnum() or c in "._-" else "_" for c in f"{run_id}_{seat_id}")
        sdir = self.root / safe_id
        bdir = sdir / "bundle"
        odir = sdir / "out"
        hdir = sdir / "home"
        tdir = sdir / "tmp"
        if sdir.exists():
            shutil.rmtree(sdir)
        for d in (sdir, bdir, odir, hdir, tdir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(sdir, 0o755)
        for d in (odir, hdir, tdir):
            os.chown(d, uid, gid)
            os.chmod(d, 0o700)

        items = []
        for idx, ref in enumerate(refs, start=1):
            raw = artifacts.read_bytes(ref, run_id=run_id)
            fname = f"item_{idx:03d}.dat"
            fpath = bdir / fname
            fpath.write_bytes(raw)
            os.chmod(fpath, 0o444)
            items.append({"name": fname, "bytes": len(raw)})
        brief = bdir / "brief.json"
        brief.write_text(strict_json_dumps({"question": question, "items": items}), encoding="utf-8")
        os.chmod(brief, 0o444)
        os.chmod(bdir, 0o555)

        info = {
            "seat_id": seat_id, "uid": uid, "gid": gid, "user": uname,
            "seat_dir": str(sdir), "bundle_dir": str(bdir), "out_dir": str(odir),
            "home_dir": str(hdir), "tmp_dir": str(tdir),
            "bundle_files": sorted(p.name for p in bdir.iterdir()),
        }
        self._seats[seat_id] = info
        return info

    def ensure_provisioned(
        self,
        *,
        seat_id: str,
        run_id: str,
        artifacts: ArtifactStore,
        refs: Sequence[str],
        question: str,
        bundle_dir: str | None = None,
    ) -> dict[str, Any]:
        """Re-hydrate blind seat metadata across process restarts (reusing surviving bundle or re-provisioning)."""
        if seat_id in self._seats:
            return self._seats[seat_id]
        if bundle_dir:
            bdir = Path(bundle_dir)
            sdir = bdir.parent
            odir, hdir, tdir = sdir / "out", sdir / "home", sdir / "tmp"
            if bdir.is_dir() and odir.is_dir() and hdir.is_dir() and tdir.is_dir():
                uid, gid, uname = _resolve_unprivileged_user()
                info = {
                    "seat_id": seat_id, "uid": uid, "gid": gid, "user": uname,
                    "seat_dir": str(sdir), "bundle_dir": str(bdir), "out_dir": str(odir),
                    "home_dir": str(hdir), "tmp_dir": str(tdir),
                    "bundle_files": sorted(p.name for p in bdir.iterdir()),
                }
                self._seats[seat_id] = info
                return info
        return self.provision(seat_id=seat_id, run_id=run_id, artifacts=artifacts, refs=refs, question=question)

    def exec_command(self, seat_id: str, command: str, *, timeout_seconds: float = 60.0) -> dict[str, Any]:
        info = self._seats.get(seat_id)
        if info is None:
            raise ScopeDenied(f"blind sandbox not provisioned for seat {seat_id!r}")
        uid, gid = int(info["uid"]), int(info["gid"])
        env = {
            "PATH": _build_blind_path(self.root),
            "HOME": info["home_dir"],
            "TMPDIR": info["tmp_dir"],
            "GX_BLIND_BUNDLE": info["bundle_dir"],
            "GX_BLIND_OUT": info["out_dir"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        # Drop real kernel UID/GID/groups first (DAC blocks lead 0700 workspace), then enter fresh user+net namespace!
        def _demote() -> None:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)

        cmd = [str(self.unshare_bin), "-U", "-n", "--", "/bin/sh", "-c", command]
        proc = subprocess.run(
            cmd,
            cwd=info["out_dir"],
            env=env,
            preexec_fn=_demote,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 and "unshare:" in proc.stderr:
            raise ScopeDenied(f"blind=True physical network isolation failed (no silent downgrade): {proc.stderr.strip()}")
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "blind": True,
            "uid": uid,
        }

    def collect_submissions(
        self,
        seat_id: str,
        *,
        artifacts: ArtifactStore,
        run_id: str,
        prior_submissions: Sequence[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        info = self._seats.get(seat_id)
        if info is None:
            return []
        seen = self._sealed_by_seat.setdefault(seat_id, {})
        for ps in prior_submissions:
            if isinstance(ps, Mapping) and ps.get("name") and ps.get("sha256") and ps.get("ref"):
                seen.setdefault((str(ps["name"]), str(ps["sha256"])), dict(ps))
        out = []
        odir = Path(info["out_dir"])
        if odir.is_dir():
            for p in sorted(odir.rglob("*")):
                if p.is_file() and not p.is_symlink():
                    rel = p.relative_to(odir).as_posix()
                    raw = p.read_bytes()
                    sha = hashlib.sha256(raw).hexdigest()
                    if (rel, sha) in seen:
                        continue
                    art = artifacts.seal(run_id, raw, media_type="application/octet-stream", object_type="gx.blind_submission/1", origin_ref=f"blind:{seat_id}")
                    rec = {"name": rel, "ref": art.ref, "sha256": art.sha256, "bytes": art.bytes}
                    seen[(rel, sha)] = rec
                    out.append(rec)
        return out

    def cleanup(self) -> None:
        if self._owns_root and self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
