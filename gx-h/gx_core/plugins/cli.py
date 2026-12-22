"""Operator commands for locally reviewed GX plugin packages."""

import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .. import config


def add_commands(commands: argparse._SubParsersAction) -> None:
    group = commands.add_parser("plugin", help="Manage installed research plugins")
    actions = group.add_subparsers(dest="action", required=True)
    digest = actions.add_parser("digest", help="Calculate the content digest of a package")
    install = actions.add_parser("install", help="Install a package matching the reviewed digest")
    for action in (digest, install):
        source = action.add_mutually_exclusive_group(required=True)
        source.add_argument("source", nargs="?", type=Path, help="Package directory")
        source.add_argument("--proposal", metavar="REF", help="Run-owned knowledge Skill proposal artifact")
        action.add_argument("--state", type=Path, help="Existing GX state directory for --proposal")
    install.add_argument("--sha256", required=True)
    install.add_argument(
        "--write-index",
        action="store_true",
        help="Verify release invariants, atomically rewrite static_catalog_index.json, and read back; rolls back catalog entry if invariants fail",
    )
    admit = actions.add_parser("admit", help="Install a reviewed local measurement package after its public controls pass")
    admit.add_argument("source", type=Path, help="Local versioned GX package directory")
    admit.add_argument("--sha256", required=True, help="Reviewed package digest")
    admit.add_argument("--fixtures", type=Path, required=True, help="Public numerical controls (gx.plugin-fixtures/1)")
    admit.add_argument(
        "--write-index",
        action="store_true",
        help="After controls pass and install succeeds, verify release invariants, rewrite static_catalog_index.json, and read back; rolls back catalog entry if invariants fail",
    )
    actions.add_parser("list", help="List operator-approved install records")
    verify = actions.add_parser("verify", help="Load the exact versions and their dependencies")
    verify.add_argument("plugins", nargs="*", metavar="ID@VERSION")
    verify.add_argument("--catalog", action="store_true", help="Also run full release catalog invariants")
    verify_cat = actions.add_parser(
        "verify-catalog",
        help="Verify full release catalog, routing, site policy, and package invariants",
    )
    verify_cat.add_argument(
        "--write-index",
        action="store_true",
        help="Regenerate and atomically write config/static_catalog_index.json after invariants pass",
    )
    verify_cat.add_argument(
        "--expect-default-method",
        action="append",
        dest="expected_default_methods",
        default=None,
        metavar="CAP@VER",
        help="Require the named capability@version to be active and default-site selectable",
    )
    comp = actions.add_parser("compile", help="Compile a pure-AST GX_METHOD_SPEC source into a native plugin package")
    comp.add_argument("source", type=Path, help="Python file containing one top-level GX_METHOD_SPEC literal")
    comp.add_argument("--out", required=True, type=Path, help="New or empty output package directory")
    from gx_libs.gx_plugin_build.draft_promoter import add_command as add_promote_command
    add_promote_command(actions)
    group.set_defaults(deployment_handler=run)


@contextmanager
def _catalog_writer(path):
    with path.with_name(".plugin-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write_catalog(path, content):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            json.dump(content, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(name, path.stat().st_mode & 0o777)
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def _install(source, expected, root, catalog_path):
    from .catalog import read_package
    return _install_files(read_package(source), expected, root, catalog_path)


def _install_files_unlocked(files, expected, root, catalog_path):
    """Install package files and register in workflow_packages.json; caller MUST hold `_catalog_writer`."""
    from .catalog import digest_files, package_digest
    from .manifest import parse_manifest

    digest = digest_files(files)
    if digest != expected:
        raise ValueError(f"reviewed digest mismatch: package digest is {digest}")
    manifest = parse_manifest(files["gx_plugin.json"])
    if manifest.kind == "knowledge":
        from .knowledge import read_skill
        read_skill(files)
    relative = f"{manifest.id}/{manifest.version}"
    destination = root / relative
    record = {"path": relative, "sha256": digest}
    created_destination = None
    catalog = json.loads(catalog_path.read_bytes())
    entries = catalog.setdefault("plugins", [])
    archived = catalog.get("archived_plugins", [])
    matches = [row for row in entries + archived if row["path"] == relative]
    if matches and matches != [record]:
        raise ValueError(f"installed version has a conflicting catalog record: {relative}")
    if root.is_symlink() or destination.parent.is_symlink() or destination.is_symlink():
        raise ValueError(f"install directory must be a physical directory: {relative}")
    if destination.exists():
        if package_digest(destination) != digest:
            raise ValueError(f"installed files differ from the reviewed package: {relative}")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as stage:
            tree = Path(stage) / "package"
            tree.mkdir()
            for filename, data in files.items():
                target = tree / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            os.rename(tree, destination)
        created_destination = destination
    if record not in entries:
        if record in archived:
            archived.remove(record)
        entries.append(record)
        _write_catalog(catalog_path, catalog)
    return {"id": manifest.id, "version": manifest.version, **record}, created_destination


def _install_files(files, expected, root, catalog_path):
    with _catalog_writer(catalog_path):
        installed, _ = _install_files_unlocked(files, expected, root, catalog_path)
    return installed


def _package_files(args):
    from .catalog import read_package

    if args.source is not None:
        if args.state is not None:
            raise ValueError("--state is only used with --proposal")
        return read_package(args.source)
    if args.state is None:
        raise ValueError("Supply the proposal's --state directory")

    from ..p0.cli import existing_db
    from ..p0.knowledge_skills import package_for_operator
    with closing(existing_db(args.state.expanduser().resolve(), readonly=True)) as conn:
        return package_for_operator(conn, args.proposal)


def _declared_units(loaded):
    """How the unit each method declares for a metric will be read. Listed for review; it never fails a plugin."""
    from ..p0.scientific_readings import Scale
    from ..p0.scientific_units import intrinsic_kind, unit_spec
    read = {}
    for ref in loaded.contributions.capabilities:
        if "@" in ref and "/" not in ref:
            continue
        for output in json.loads(loaded.read_file(ref))["manifest"]["outputs"]:
            for metric, spec in output.get("metric_specs", {}).items():
                for text in {spec["unit"], spec.get("source_unit", spec["unit"])}:
                    read.setdefault(Scale.declared(text, plugin=(loaded.pin.id, loaded.pin.version), metric=metric,
                                                   kind=spec.get("quantity_kind")), set()).add(metric)
    listed = []
    for scale, metrics in sorted(read.items(), key=lambda item: repr(item[0])):
        known, kind = unit_spec(scale.unit, scale.kind), scale.kind or intrinsic_kind(scale.unit)
        # The category is what a comparison checks before it converts: the dimensions, or a named class such as angle.
        listed.append({"declared": scale.written, "read_as": scale.unit if known else None,
                       **({"category": known[1]} if known else {}), **({"quantity_kind": kind} if kind else {}),
                       "metrics": sorted(metrics)})
    return listed


#: No input role can be spelled so. The purpose a port gets under this name is what its name adds nothing to.
_ANY_OTHER_PORT = "-"


def _undeclared_ports(loaded):
    """The purpose the host gives each input port whose method declares none for it, and whether the port's name
    decides it. Listed for review; it never fails a plugin."""
    from ..capabilities import manifest as capability_manifest
    from ..p0.consumption_gate import resolve_port_purpose
    listed = []
    for ref in loaded.contributions.capabilities:
        if "@" in ref and "/" not in ref:
            continue
        method = json.loads(loaded.read_file(ref))["manifest"]
        capability = f"{method['capability_id']}@{method['version']}"
        declared = capability_manifest.handoff_port_purposes(method)
        for role in capability_manifest.ordered_input_roles(method):
            if role in declared:
                continue
            purpose, governed = resolve_port_purpose(capability, port_role=role, manifest_doc=method)
            unnamed = resolve_port_purpose(capability, port_role=_ANY_OTHER_PORT, manifest_doc=method)
            listed.append({"capability": capability, "port": role, "read_as": str(purpose), "governed": governed,
                           **({"by_name": True} if (purpose, governed) != unnamed else {})})
    return listed


def _declared_verifiers(loaded, registry):
    """Validate every capability's declared gx.method_contract/1.verifier inside this plugin's own closure."""
    from ..capabilities.contract import manifest_verifier_decl
    from .goal import dependency_closure, resolve_verifier_in_plugins

    closure_plugins = dependency_closure(registry.plugins.values(), loaded)

    resolved = []
    problems = []
    for ref in loaded.contributions.capabilities:
        if "@" in ref and "/" not in ref:
            continue
        method = json.loads(loaded.read_file(ref))["manifest"]
        decl = manifest_verifier_decl(method)
        if decl is None:
            continue
        capability = f"{method['capability_id']}@{method['version']}"
        res = resolve_verifier_in_plugins(
            closure_plugins,
            owner=loaded.pin,
            verifier_id=decl["id"],
            expected_digest=decl.get("digest"),
        )
        if res.error_code is not None:
            problems.append(f"{capability}: {res.error_message}")
        elif res.verifier is not None:
            resolved.append({
                "capability": capability,
                "verifier_id": res.verifier.verifier_id,
                "verifier_digest": res.verifier.verifier_digest,
                "verifier_scope": res.verifier.verifier_scope,
            })
    return resolved, problems


def _restore_publish_state_locked(
    *,
    catalog_path: Path,
    index_path: Path,
    prior_catalog_bytes: bytes | None,
    prior_index_bytes: bytes | None,
) -> bool:
    """Restore BOTH workflow_packages.json and static_catalog_index.json under `_catalog_writer` and verify."""
    from . import static_catalog_index

    try:
        if prior_catalog_bytes is not None:
            static_catalog_index._atomic_write_bytes(catalog_path, prior_catalog_bytes)
        if prior_index_bytes is not None:
            static_catalog_index._atomic_write_bytes(index_path, prior_index_bytes, mode=0o600)
        else:
            index_path.unlink(missing_ok=True)
        static_catalog_index.clear_caches()
        cat_ok = prior_catalog_bytes is None or (
            catalog_path.is_file() and catalog_path.read_bytes() == prior_catalog_bytes
        )
        idx_ok = (
            (index_path.is_file() and index_path.read_bytes() == prior_index_bytes)
            if prior_index_bytes is not None
            else (not index_path.exists())
        )
        return bool(cat_ok and idx_ok)
    except Exception:
        static_catalog_index.clear_caches()
        return False


def _publish_index_locked(
    *,
    harness_root: Path,
    config_dir: Path,
    install_root: Path,
    catalog_path: Path,
    prior_catalog_bytes: bytes | None,
    prior_index_bytes: bytes | None,
    created_package_path: Path | None = None,
    expected_default_methods=None,
) -> dict:
    """Verify release catalog, rewrite static_catalog_index.json, and read back under an active `_catalog_writer`.

    Semantics: crash-recoverable in-process one-command publish (NOT a concurrent-reader atomic
    directory switchpoint). On any invariant failure or exception (build/write/readback), BOTH
    `workflow_packages.json` and `static_catalog_index.json` are restored together and verified before
    reporting `rolled_back=True`. Any newly copied content-addressed package directory is retained
    inert/unregistered on disk (never deleted, preserving replay/retry safety) and reported via
    `retained_unregistered_package_path`.
    """
    from . import catalog_invariants, static_catalog_index

    idx_path = static_catalog_index.index_path(config_dir)

    def _fail(problems: list[str]) -> dict:
        rolled_back = _restore_publish_state_locked(
            catalog_path=catalog_path,
            index_path=idx_path,
            prior_catalog_bytes=prior_catalog_bytes,
            prior_index_bytes=prior_index_bytes,
        )
        out = {
            "ok": False,
            "rolled_back": rolled_back,
            "publish_semantics": "recoverable_one_command",
            "problems": list(problems),
        }
        if created_package_path is not None:
            out["retained_unregistered_package_path"] = str(created_package_path)
        return out

    try:
        report = catalog_invariants.release_catalog_report(
            config_dir=config_dir,
            install_root=install_root,
            expected_default_methods=expected_default_methods,
            return_registry=True,
        )
        reg_all = report.pop("_registry", None)
        other_problems = [
            p for p in report["problems"]
            if not p.startswith(f"{static_catalog_index.INDEX_FILENAME}:")
        ]
        if other_problems or reg_all is None:
            return _fail(other_problems or list(report["problems"]))
        fresh_doc = static_catalog_index.build_index(
            harness_root, config_dir, install_root=install_root, registry=reg_all,
        )
        out_path = static_catalog_index.write_index(fresh_doc, config_dir=config_dir)
        readback = catalog_invariants.release_catalog_report(
            config_dir=config_dir,
            install_root=install_root,
            expected_default_methods=expected_default_methods,
        )
        if not readback["ok"]:
            return _fail(list(readback["problems"]))
        return {
            "ok": True,
            "rolled_back": False,
            "publish_semantics": "recoverable_one_command",
            "static_catalog_index_path": str(out_path),
            "static_catalog_invalidation_key": fresh_doc["invalidation_key"],
            "problems": [],
            "checked": report.get("checked"),
            **({"advisories": report["advisories"]} if "advisories" in report else {}),
        }
    except Exception as exc:
        return _fail([f"publish_exception: {type(exc).__name__}: {exc}"])


def _install_and_publish(
    files,
    expected: str,
    *,
    harness_root: Path,
    config_dir: Path,
    install_root: Path,
    catalog_path: Path,
    write_index: bool,
) -> tuple[dict, bool]:
    """Install package files and (when requested) publish index under ONE `_catalog_writer` lock."""
    from . import static_catalog_index

    if not write_index:
        return _install_files(files, expected, install_root, catalog_path), False
    idx_path = static_catalog_index.index_path(config_dir)
    with _catalog_writer(catalog_path):
        prior_catalog_bytes = catalog_path.read_bytes() if catalog_path.is_file() else None
        prior_index_bytes = idx_path.read_bytes() if idx_path.is_file() else None
        result, created_path = _install_files_unlocked(files, expected, install_root, catalog_path)
        pub = _publish_index_locked(
            harness_root=harness_root,
            config_dir=config_dir,
            install_root=install_root,
            catalog_path=catalog_path,
            prior_catalog_bytes=prior_catalog_bytes,
            prior_index_bytes=prior_index_bytes,
            created_package_path=created_path,
        )
        pub.pop("checked", None)
        pub.pop("advisories", None)
        result["catalog_publish"] = pub
        return result, not pub["ok"]


def _finalize_recoverable_publish(
    *,
    harness_root: Path,
    config_dir: Path,
    install_root: Path,
    catalog_path: Path,
    prior_catalog_bytes: bytes | None,
    prior_index_bytes: bytes | None = None,
    created_package_path: Path | None = None,
) -> dict:
    """Standalone wrapper around `_publish_index_locked` acquiring `_catalog_writer` once."""
    from . import static_catalog_index

    idx_path = static_catalog_index.index_path(config_dir)
    with _catalog_writer(catalog_path):
        eff_prior_idx = prior_index_bytes if prior_index_bytes is not None else (
            idx_path.read_bytes() if idx_path.is_file() else None
        )
        pub = _publish_index_locked(
            harness_root=harness_root,
            config_dir=config_dir,
            install_root=install_root,
            catalog_path=catalog_path,
            prior_catalog_bytes=prior_catalog_bytes,
            prior_index_bytes=eff_prior_idx,
            created_package_path=created_package_path,
        )
        pub.pop("checked", None)
        pub.pop("advisories", None)
        return pub


def run(args):
    from ..p0.operator import authorize_project, local_context
    authorize_project(local_context(None), None)
    catalog = config.CONFIG_DIR / "workflow_packages.json"
    root = config.HARNESS_ROOT / "plugins" / "installed"
    failed = False
    if args.action == "digest":
        from .catalog import digest_files
        result = {"sha256": digest_files(_package_files(args))}
    elif args.action == "install":
        result, failed = _install_and_publish(
            _package_files(args),
            args.sha256,
            harness_root=config.HARNESS_ROOT,
            config_dir=config.CONFIG_DIR,
            install_root=root,
            catalog_path=catalog,
            write_index=bool(getattr(args, "write_index", False)),
        )
    elif args.action == "admit":
        from .admission import admit
        from .catalog import read_package
        write_idx = bool(getattr(args, "write_index", False))
        # Run slow fixture verification outside `_catalog_writer`, then install + publish under ONE lock.
        result = admit(args.source, args.sha256, args.fixtures, root, catalog, install=not write_idx)
        failed = not result["passed"]
        if not failed and write_idx:
            installed, pub_failed = _install_and_publish(
                read_package(args.source),
                args.sha256,
                harness_root=config.HARNESS_ROOT,
                config_dir=config.CONFIG_DIR,
                install_root=root,
                catalog_path=catalog,
                write_index=True,
            )
            pub = installed.pop("catalog_publish")
            if not pub_failed:
                result["installed"] = installed
            result["catalog_publish"] = pub
            failed = pub_failed
    elif args.action == "list":
        result = {"plugins": json.loads(catalog.read_bytes()).get("plugins", [])}
    elif args.action == "compile":
        from gx_libs.gx_plugin_build.thin_compiler import compile_package
        result = compile_package(args.source, args.out)
    elif args.action == "promote-draft":
        from gx_libs.gx_plugin_build.draft_promoter import promote_draft_cli
        result = promote_draft_cli(args)
    elif args.action == "verify-catalog":
        from . import catalog_invariants, static_catalog_index
        write_idx = bool(getattr(args, "write_index", False))
        expected_defaults = getattr(args, "expected_default_methods", None)
        if write_idx:
            idx_path = static_catalog_index.index_path(config.CONFIG_DIR)
            with _catalog_writer(catalog):
                prior_catalog_bytes = catalog.read_bytes() if catalog.is_file() else None
                prior_index_bytes = idx_path.read_bytes() if idx_path.is_file() else None
                pub = _publish_index_locked(
                    harness_root=config.HARNESS_ROOT,
                    config_dir=config.CONFIG_DIR,
                    install_root=root,
                    catalog_path=catalog,
                    prior_catalog_bytes=prior_catalog_bytes,
                    prior_index_bytes=prior_index_bytes,
                    expected_default_methods=expected_defaults,
                )
            checked = dict(pub.pop("checked", None) or {})
            advisories = pub.pop("advisories", None)
            if pub["ok"]:
                checked["static_catalog_index"] = "written"
            result = {
                "ok": pub["ok"],
                "problems": pub["problems"],
                "checked": checked,
                **({"advisories": advisories} if advisories is not None else {}),
                **({"rolled_back": pub["rolled_back"]} if not pub["ok"] else {}),
                **({"static_catalog_index_path": pub["static_catalog_index_path"]} if "static_catalog_index_path" in pub else {}),
                **({"static_catalog_invalidation_key": pub["static_catalog_invalidation_key"]} if "static_catalog_invalidation_key" in pub else {}),
            }
        else:
            result = catalog_invariants.release_catalog_report(
                config_dir=config.CONFIG_DIR,
                install_root=root,
                expected_default_methods=expected_defaults,
                return_registry=False,
            )
        failed = not result["ok"]
    else:
        from .loader import bootstrap
        from . import catalog_invariants
        if not args.plugins and not getattr(args, "catalog", False):
            raise ValueError("Specify one or more ID@VERSION plugins, or pass --catalog")
        selected = []
        for ref in args.plugins:
            identity = ref.split("@")
            if len(identity) != 2 or not all(identity):
                raise ValueError(f"expected an exact plugin ID@VERSION, got {ref!r}")
            selected.append(tuple(identity))
        plugins = []
        failures = {}
        if selected:
            registry = bootstrap(root, catalog, selected)
            failures = {"@".join(ref): reason for ref, reason in registry.failures.items()}
            for identity in registry.order:
                loaded = registry.get(*identity)
                pin = loaded.pin
                contributions = loaded.contributions
                units = _declared_units(loaded)
                ports = _undeclared_ports(loaded)
                declared_verifiers, verifier_problems = _declared_verifiers(loaded, registry)
                taxonomy_problems = catalog_invariants.package_taxonomy_problems(loaded)
                taxonomy_warnings = catalog_invariants.package_taxonomy_warnings(loaded)
                all_problems = [*verifier_problems, *taxonomy_problems]
                if all_problems:
                    failures[f"{pin.id}@{pin.version}"] = "; ".join(all_problems)
                plugins.append({
                    "id": pin.id, "version": pin.version, "sha256": pin.digest,
                    "namespace": loaded.namespace,
                    **({"metric_units": units} if units else {}),
                    **({"undeclared_ports": ports} if ports else {}),
                    **({"declared_verifiers": declared_verifiers} if declared_verifiers else {}),
                    **({"taxonomy_warnings": taxonomy_warnings} if taxonomy_warnings else {}),
                    "contributions": {
                        **({"knowledge_skills": [loaded.knowledge_skill["reference"]]} if loaded.knowledge_skill else {}),
                        "workflows": sorted("@".join(ref) for ref in contributions.workflows),
                        "tools": sorted(contributions.tools),
                        "capabilities": sorted(contributions.capabilities),
                        **({"research_modules": sorted("@".join(ref) for ref in contributions.research_modules)}
                           if contributions.research_modules else {}),
                        **({"verifiers": sorted(contributions.verifiers)}
                           if contributions.verifiers else {}),
                    },
                })
        result = {
            "plugins": plugins,
            "failures": failures,
        }
        if getattr(args, "catalog", False):
            cat_rep = catalog_invariants.release_catalog_report(config_dir=config.CONFIG_DIR, install_root=root)
            result["catalog"] = cat_rep
            if not cat_rep["ok"]:
                failures["__catalog__"] = "; ".join(cat_rep["problems"])
        failed = bool(failures)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(failed)
