"""Register the station's scientific execution environments from a portable declaration.

``config/science_environments.json`` names each environment with site tokens rather than
host paths, so the same file ships to the slim deployment. This module resolves the tokens
from the process environment and hands the result to the existing environment owner, which
runs its own probe and writes the observed status. Nothing here declares readiness.

The control plane stays stdlib-only: a scientific interpreter is reached by absolute path,
never by activation.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping

from .. import config
from ..errors import SchemaInvalid
from . import environments

CONFIG_NAME = "science_environments.json"
CONFIG_DIR_OVERRIDE: Path | None = None
SCHEMA = "gx.science_environments/1"
_TOKEN = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")

#: Site roots this declaration may interpolate, with the default each one falls back to.
ROOT_DEFAULTS = {
    "GX_CONDA_ROOT": "${GX_ASH_PROJ_ROOT}/conda/envs",
    "GX_WEIGHTS_ROOT": "${GX_ASH_PROJ_ROOT}/GX-harness/models",
    "GX_DATA_ROOT": "${GX_ASH_PROJ_ROOT}",
}


def document() -> dict[str, Any]:
    base_dir = CONFIG_DIR_OVERRIDE if CONFIG_DIR_OVERRIDE is not None else config.CONFIG_DIR
    path = base_dir / CONFIG_NAME
    if not path.is_file():
        raise SchemaInvalid(f"{CONFIG_NAME} is not installed at this station",
                            details={"path": str(path)})
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise SchemaInvalid(f"{CONFIG_NAME} must declare schema {SCHEMA}",
                            details={"observed": data.get("schema")})
    return data


def roots(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve the site roots, reporting the first one that is neither set nor derivable."""
    supplied = dict(overrides or {})
    resolved: dict[str, str] = {}
    base = supplied.get("GX_ASH_PROJ_ROOT") or os.environ.get("GX_ASH_PROJ_ROOT")
    if base:
        resolved["GX_ASH_PROJ_ROOT"] = base
    for name, default in ROOT_DEFAULTS.items():
        value = supplied.get(name) or os.environ.get(name)
        if not value:
            if not base:
                raise SchemaInvalid(
                    f"set {name}, or GX_ASH_PROJ_ROOT so it can default to {default}",
                    details={"root": name, "default": default})
            value = default.replace("${GX_ASH_PROJ_ROOT}", base)
        resolved[name] = value
    return resolved


def _expand(value: str, site: Mapping[str, str]) -> str:
    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in site:
            raise SchemaInvalid(f"{CONFIG_NAME} refers to unknown site root {name}",
                                details={"root": name, "known": sorted(site)})
        return site[name]

    return _TOKEN.sub(swap, value)


def spec_for(env_id: str, overrides: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """Resolve a single declared environment from config/science_environments.json, or None if undeclared."""
    entry = next((e for e in document()["environments"] if e.get("env_id") == env_id), None)
    if entry is None:
        return None
    site = roots(overrides)
    spec: dict[str, Any] = {"env_id": entry["env_id"], "kind": entry["kind"]}
    for key in ("prefix", "python_executable"):
        if entry.get(key):
            spec[key] = _expand(entry[key], site)
    for key in ("requirements", "binaries", "binary_probes", "limitations", "execution_host"):
        if entry.get(key):
            spec[key] = entry[key]
    problems = environments.spec_problems(spec)
    if problems:
        raise SchemaInvalid(
            f"declared environment {entry['env_id']!r} is not a usable specification: "
            f"{problems[0]}", details={"env_id": entry["env_id"], "problems": problems})
    return spec


def ensure_registered(
    conn,
    env_id: str,
    *,
    actor: str = "gx-env-auto",
    overrides: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Lazily probe and register one declared environment on first use, reusing valid records.

    Both production and tests share this exact path; tests only swap site data
    (e.g. GX_ASH_PROJ_ROOT or config.CONFIG_DIR). Never runs a probe inside an active
    SQLite transaction and never raises on a missing/unconfigured site root or broken env.
    """
    from .. import contracts

    if not env_id or env_id == "control-plane-python":
        return None
    view = environments.readiness_view(conn, env_id)
    if view["registered"]:
        if view["ready"] or view["same_host"]:
            return {
                "env_id": env_id,
                "status": view["status"],
                "ready": bool(view["ready"]),
                "reused": True,
                "reasons": list(view.get("probe_reasons") or view.get("reasons") or ()),
            }
    if conn.in_transaction:
        return None
    try:
        spec = spec_for(env_id, overrides=overrides)
    except SchemaInvalid:
        return None
    if spec is None:
        return None
    observed = environments.probe(spec)  # starts processes: strictly outside any transaction
    written = environments.register(conn, spec, actor=actor, run_probe=False, observed=observed)
    ready_states = set(contracts.states()["machines"][environments.MACHINE]["ready"])
    return {
        "env_id": written["env_id"],
        "status": written["environment_status"],
        "ready": written["environment_status"] in ready_states,
        "reused": False,
        "reasons": list(written.get("reasons") or ()),
    }


def specs(overrides: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Expand the declaration into environment specifications ready for the owner.

    ``{env.prefix}`` is left in place: it is the owner's own placeholder, resolved against
    the prefix it just resolved, and keeps the interpreter path out of this file.
    """
    site = roots(overrides)
    out: list[dict[str, Any]] = []
    for entry in document()["environments"]:
        spec: dict[str, Any] = {"env_id": entry["env_id"], "kind": entry["kind"]}
        for key in ("prefix", "python_executable"):
            if entry.get(key):
                spec[key] = _expand(entry[key], site)
        for key in ("requirements", "binaries", "binary_probes", "limitations", "execution_host"):
            if entry.get(key):
                spec[key] = entry[key]
        problems = environments.spec_problems(spec)
        if problems:
            raise SchemaInvalid(
                f"declared environment {entry['env_id']!r} is not a usable specification: "
                f"{problems[0]}", details={"env_id": entry["env_id"], "problems": problems})
        out.append(spec)
    return out


def mounts(overrides: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Logical mount points under ``gx-h/var`` that a method manifest reaches with {harness}.

    A manifest must not carry a host path, and an upstream model repository does not live
    inside the harness. The station links it in once, exactly as the yeast archive snapshot
    is linked at ``var/science-assets/yeast-archive``, and the manifest refers to the link.
    """
    site = roots(overrides)
    out = []
    for entry in document().get("mounts", []):
        target = Path(_expand(entry["source"], site))
        link = config.HARNESS_ROOT / "var" / entry["mount"]
        out.append({"mount": entry["mount"], "kind": entry.get("kind", "data"),
                    "purpose": entry.get("purpose", ""), "expect": list(entry.get("expect", [])),
                    "optional": bool(entry.get("optional", False)),
                    "source": target, "link": link})
    return out


def mount_all(overrides: Mapping[str, str] | None = None, *, apply: bool) -> list[dict[str, Any]]:
    """Create or check each declared link. Never follows a link to decide it is correct."""
    rows = []
    for item in mounts(overrides):
        link, source = item["link"], item["source"]
        row = {"mount": item["mount"], "source": str(source), "link": str(link)}
        if item.get("optional"):
            row["optional"] = True
        if not source.is_dir():
            row.update(status="SOURCE_MISSING")
            rows.append(row)
            continue
        current = os.readlink(link) if link.is_symlink() else None
        if current == str(source):
            row.update(status="LINKED")
        elif current is not None or link.exists():
            row.update(status="CONFLICT", present=current or "a real path")
        elif apply:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(source)
            row.update(status="LINKED", created=True)
        else:
            row.update(status="ABSENT")
        if row["status"] == "LINKED":
            missing = [name for name in item["expect"] if not (link / name).exists()]
            if missing:
                row.update(status="INCOMPLETE", missing=missing)
        rows.append(row)
    return rows


def families() -> dict[str, list[str]]:
    """env_id -> the capability families the station expects it to serve."""
    return {entry["env_id"]: list(entry.get("families", []))
            for entry in document()["environments"]}


def register_all(conn, *, actor: str, only: set[str] | None = None,
                 overrides: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Probe and register each declared environment. The probe runs outside any transaction."""
    results = []
    for spec in specs(overrides):
        if only is not None and spec["env_id"] not in only:
            continue
        observed = environments.probe(spec)  # starts processes: before any transaction
        written = environments.register(conn, spec, actor=actor, run_probe=False, observed=observed)
        results.append({
            "env_id": written["env_id"],
            "status": written["environment_status"],
            "probed_at": written["probed_at"],
            "readiness_basis": written["readiness_basis"],
            "reasons": written["reasons"],
            "resolved_interpreter": observed["resolved"].get("python_executable"),
            "requirements": observed.get("requirements", {}),
        })
    return results


# --------------------------------------------------------------------------------- CLI

def add_commands(subparsers) -> None:
    declare = subparsers.add_parser(
        "science-env", help="Declare, probe and register the station's scientific environments")
    declare.set_defaults(command="science-env", deployment_handler=_run)
    declare.add_argument("action", choices=("list", "register", "mounts", "mount"),
                         help="list resolves the declaration without touching a store; "
                              "register probes each environment and records the observed status; "
                              "mounts checks the declared links and mount creates the missing ones")
    declare.add_argument("--state", type=Path,
                         help="Project state directory whose gx.db receives the registration")
    declare.add_argument("--env-id", action="append",
                         help="Limit the action to this environment; repeat for several")
    declare.add_argument("--family", help="Limit the action to environments serving this family")


def _selected(args) -> set[str] | None:
    chosen = set(args.env_id or ())
    if args.family:
        chosen |= {env for env, names in families().items() if args.family in names}
    return chosen or None


def _run(args) -> int:
    from contextlib import closing

    from ..native_release import native_state
    from ..persistence import store

    only = _selected(args)
    if args.action in ("mounts", "mount"):
        rows = mount_all(apply=args.action == "mount")
        worst = 0
        for row in rows:
            extra = ""
            if row.get("missing"):
                extra = f"  missing={row['missing']}"
            elif row["status"] == "CONFLICT":
                extra = f"  present={row.get('present')}"
            elif row["status"] == "SOURCE_MISSING":
                opt = " (optional)" if row.get("optional") else ""
                extra = f"  source={row['source']}{opt}"
            print(f"{row['mount']:<34} {row['status']:<16}{extra}")
            if row["status"] != "LINKED" and not (row.get("optional") and row["status"] == "SOURCE_MISSING"):
                worst = 1
        return worst
    if args.action == "list":
        mapping = families()
        for spec in specs():
            if only is not None and spec["env_id"] not in only:
                continue
            tags = ",".join(mapping.get(spec["env_id"], [])) or "-"
            print(f"{spec['env_id']:<24} {spec['kind']:<14} {tags:<34} {spec.get('prefix', '-')}")
        return 0
    if not args.state:
        print("science-env register needs --state DIR", flush=True)
        return 1
    directory = args.state.resolve()
    # Take the same release guard every other state-touching command takes, so a state
    # directory this command creates carries the release marker and no driver is racing it.
    with native_state(directory), closing(store.open_store(directory / "gx.db")) as conn:
        rows = register_all(conn, actor="operator", only=only)
    worst = 0
    for row in rows:
        unmet = [name for name, item in row["requirements"].items() if not item.get("met")]
        detail = ""
        if row["status"] != "HEALTHY":
            detail = "  " + "; ".join(row["reasons"][:2]) if row["reasons"] else ""
        if unmet:
            detail += f"  unmet={unmet}"
        print(f"{row['env_id']:<24} {row['status']:<10}{detail}")
        if row["status"] == "BROKEN":
            worst = 1
    print(f"registered {len(rows)} environment(s)")
    return worst
