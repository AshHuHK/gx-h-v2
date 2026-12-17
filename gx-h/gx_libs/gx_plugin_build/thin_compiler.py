"""1A Pure-AST Single-Source Thin Plugin Compiler (`2C-C1`).

Build-time only (never imported by `gx_core/plugins/loader.py`).
- Parses a single explicit Python entry file with `ast.parse` ONLY (zero execution).
- Walks the FULL top-level AST to require exactly one `GX_METHOD_SPEC` assignment and rejects
  duplicate dict keys and non-literal expressions while explicitly permitting signed numeric
  constants (`-10.0`, `+1`).
- Supports both single-method co-located scripts (preserving original script bytes untouched)
  and multi-method standalone declaration files referencing ordinary `.py` scripts (excluding
  the standalone declaration file, caches, and temp directories from the output package).
- Emits standard native GX plugin packages serialized solely through `gx_core.domain.ids.canonical_json`,
  validating every manifest through `manifest.bundle_problems` and `plugins.manifest.parse_manifest`.
"""
from __future__ import annotations

import ast
import hashlib
import math
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from gx_core.capabilities import contract as capability_contract, manifest as cap_manifest
from gx_core.domain import ids
from gx_core.plugins.catalog import digest_files
from gx_core.plugins.manifest import parse_manifest

SPEC_SYMBOL = "GX_METHOD_SPEC"
_DEFAULT_RESOURCES = {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256}
_EXCLUDED_NAMES = frozenset({"__pycache__", ".DS_Store"})


def _eval_pure_literal(node: ast.AST, *, where: str = SPEC_SYMBOL) -> Any:
    """Evaluate a pure literal AST node strictly without executing code or folding duplicate dict keys."""
    if isinstance(node, ast.Constant):
        val = node.value
        if val is None or isinstance(val, (bool, str, int)):
            return val
        if isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError(f"{where}: non-finite float literal {val!r} is not allowed")
            return val
        raise ValueError(f"{where}: unsupported constant type {type(val).__name__}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        if isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float):
            val = node.operand.value
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError(f"{where}: non-finite signed float literal is not allowed")
            return -val if isinstance(node.op, ast.USub) else +val
        raise ValueError(f"{where}: unary operator only permitted on int/float literal")
    if isinstance(node, ast.List):
        return [_eval_pure_literal(elt, where=f"{where}[{i}]") for i, elt in enumerate(node.elts)]
    if isinstance(node, ast.Tuple):
        return [_eval_pure_literal(elt, where=f"{where}[{i}]") for i, elt in enumerate(node.elts)]
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        seen: set[tuple[type, Any]] = set()
        for idx, (k_node, v_node) in enumerate(zip(node.keys, node.values)):
            if k_node is None:
                raise ValueError(f"{where}: dict unpacking (**expr) is not allowed")
            key = _eval_pure_literal(k_node, where=f"{where}.key[{idx}]")
            if not isinstance(key, str):
                raise ValueError(f"{where}: dict keys must be strings, got {type(key).__name__}")
            sig = (type(key), key)
            if sig in seen:
                raise ValueError(f"{where}: duplicate dict key {key!r}")
            seen.add(sig)
            out[key] = _eval_pure_literal(v_node, where=f"{where}.{key}")
        return out
    raise ValueError(f"{where}: non-literal expression {type(node).__name__} is forbidden")


def _iter_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out.extend(_iter_target_names(elt))
        return out
    if isinstance(target, ast.Starred):
        return _iter_target_names(target.value)
    return []


def _scan_module_scope_bindings(stmts: list[ast.stmt], *, top_level: bool, matches: list[ast.AST], errors: list[str]) -> None:
    """Walk module-scope statements (excluding def/class/lambda) to reject conditional/augmented rebinding."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if SPEC_SYMBOL in _iter_target_names(target):
                    if top_level and isinstance(target, ast.Name):
                        matches.append(stmt.value)
                    else:
                        errors.append(f"non-top-level or unpacked {SPEC_SYMBOL} assignment")
        elif isinstance(stmt, ast.AnnAssign):
            if SPEC_SYMBOL in _iter_target_names(stmt.target):
                if not top_level or not isinstance(stmt.target, ast.Name):
                    errors.append(f"non-top-level {SPEC_SYMBOL} annotated assignment")
                elif stmt.value is None:
                    errors.append(f"{SPEC_SYMBOL} annotation lacks a literal value")
                else:
                    matches.append(stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            if SPEC_SYMBOL in _iter_target_names(stmt.target):
                errors.append(f"augmented assignment to {SPEC_SYMBOL} is forbidden")
        elif isinstance(stmt, ast.Delete):
            if any(SPEC_SYMBOL in _iter_target_names(t) for t in stmt.targets):
                errors.append(f"deleting {SPEC_SYMBOL} at module scope is forbidden")
        else:
            # Check module-scope expressions for walrus rebinding (ignoring nested scopes)
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name) and child.target.id == SPEC_SYMBOL:
                    errors.append(f"walrus rebinding of {SPEC_SYMBOL} at module scope is forbidden")
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, attr, None)
                if isinstance(sub, list):
                    _scan_module_scope_bindings(sub, top_level=False, matches=matches, errors=errors)
            for handler in getattr(stmt, "handlers", None) or ():
                if isinstance(handler, ast.ExceptHandler):
                    _scan_module_scope_bindings(handler.body, top_level=False, matches=matches, errors=errors)
            for case in getattr(stmt, "cases", None) or ():
                if isinstance(getattr(case, "body", None), list):
                    _scan_module_scope_bindings(case.body, top_level=False, matches=matches, errors=errors)


def extract_method_spec(source_path: Path) -> dict[str, Any]:
    """Read `GX_METHOD_SPEC` from `source_path` using full-AST inspection with zero code execution."""
    src = Path(source_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(source_path))
    matches: list[ast.AST] = []
    errors: list[str] = []
    _scan_module_scope_bindings(tree.body, top_level=True, matches=matches, errors=errors)
    if errors:
        raise ValueError(f"Invalid module-scope {SPEC_SYMBOL} binding in {source_path.name}: {'; '.join(errors)}")
    if not matches:
        raise ValueError(f"Top-level {SPEC_SYMBOL} assignment not found in {source_path.name}")
    if len(matches) > 1:
        raise ValueError(f"Duplicate top-level {SPEC_SYMBOL} assignments ({len(matches)}) in {source_path.name}")
    value = _eval_pure_literal(matches[0], where=SPEC_SYMBOL)
    if not isinstance(value, dict):
        raise ValueError(f"{SPEC_SYMBOL} must be a dict literal, got {type(value).__name__}")
    return value


def _check_rel_posix(rel: str, *, where: str) -> str:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise ValueError(f"{where}: expected relative POSIX path, got {rel!r}")
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or p.as_posix() != rel:
        raise ValueError(f"{where}: unsafe relative path {rel!r}")
    if any(part in _EXCLUDED_NAMES or part.endswith(".pyc") for part in p.parts):
        raise ValueError(f"{where}: excluded cache/temp path {rel!r}")
    return rel


def _normalize_outputs(raw_outputs: Any, *, where: str) -> list[dict[str, Any]]:
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise ValueError(f"{where}.outputs must be a non-empty list")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_outputs):
        if not isinstance(item, Mapping):
            raise ValueError(f"{where}.outputs[{idx}] must be a dict")
        entry = dict(item)
        entry.setdefault("required", True)
        entry.setdefault("nature", "analysis")
        out.append(entry)
    return out


def _normalize_argv(method: Mapping[str, Any], *, where: str) -> list[str]:
    if "argv_template" in method and "args" in method:
        raise ValueError(f"{where}: specify either 'argv_template' or 'args', not both")
    if "argv_template" in method:
        tpl = method["argv_template"]
        if not isinstance(tpl, list) or not tpl or not all(isinstance(x, str) for x in tpl):
            raise ValueError(f"{where}.argv_template must be a non-empty list of strings")
        return list(tpl)
    args = method.get("args")
    if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
        raise ValueError(f"{where}: requires 'argv_template' or string list 'args'")
    return ["{env.python}", "-I", "-B", "{entry_script}", *args]


def _render_plugin_py(method_rel_paths: list[str], docstring: str) -> bytes:
    lines = [
        f'"""{docstring}"""',
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        "",
        "def register(ctx: Any) -> None:",
    ]
    for rel in method_rel_paths:
        lines.append(f'    ctx.capabilities.add_manifest("{rel}")')
    return ("\n".join(lines) + "\n").encode("utf-8")


def _canonical_json_bytes(doc: Any) -> bytes:
    return (ids.canonical_json(doc) + "\n").encode("utf-8")


def _validate_no_project_hook_conflict(method_manifests: list[dict[str, Any]], hooks_source: Path | None) -> None:
    """Align compile-time mutual exclusion with catalog_invariants: reject per-capability project() + summary_projection."""
    if hooks_source is None:
        return
    tree = ast.parse(hooks_source.read_text(encoding="utf-8"), filename=str(hooks_source))
    str_consts: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                str_consts[stmt.targets[0].id] = stmt.value.value
    project_caps: set[str] = set()
    unresolved_project = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        proj_kw = next((kw for kw in node.keywords if kw.arg == "project"), None)
        if proj_kw is None or (isinstance(proj_kw.value, ast.Constant) and proj_kw.value.value is None):
            continue
        cap_node = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "capability"), None)
        if isinstance(cap_node, ast.Constant) and isinstance(cap_node.value, str):
            project_caps.add(cap_node.value)
        elif isinstance(cap_node, ast.Name) and cap_node.id in str_consts:
            project_caps.add(str_consts[cap_node.id])
        else:
            unresolved_project = True
    for m in method_manifests:
        if capability_contract.manifest_summary_projection(m) is not None:
            cap = f"{m['capability_id']}@{m['version']}"
            if unresolved_project or cap in project_caps:
                raise ValueError(f"{cap}: cannot declare both plugin project() hook and manifest summary_projection")


def compile_package(
    source_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """Compile a single-source `GX_METHOD_SPEC` Python file into a standard native GX plugin package."""
    src_path = Path(source_path).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Source spec file not found: {src_path}")
    src_dir = src_path.parent
    protected_sources: list[Path] = [src_path]
    spec = extract_method_spec(src_path)

    # Normalize single-method co-located shorthand vs explicit multi-method `{package, methods}` form
    if "package" in spec or "methods" in spec:
        pkg_meta = dict(spec.get("package") or {})
        raw_methods = spec.get("methods")
        if not isinstance(raw_methods, list) or not raw_methods:
            raise ValueError("Multi-method GX_METHOD_SPEC requires a non-empty 'methods' list")
        standalone_spec = True
    else:
        pkg_meta = {
            k: spec[k]
            for k in ("id", "version", "description", "kind", "api_version", "gx_compat", "dependencies", "labels", "plugin_docstring")
            if k in spec
        }
        raw_methods = [spec]
        standalone_spec = False

    pkg_id = pkg_meta.get("id")
    pkg_ver = pkg_meta.get("version")
    pkg_desc = pkg_meta.get("description")
    if not isinstance(pkg_id, str) or not pkg_id.strip():
        raise ValueError("package.id must be a non-empty string")
    if type(pkg_ver) is not str or not pkg_ver.strip():
        raise ValueError("package.version must be a non-empty string")
    if not isinstance(pkg_desc, str) or not pkg_desc.strip():
        raise ValueError("package.description must be a non-empty string")

    files: dict[str, bytes] = {}
    extensions: list[dict[str, Any]] = []
    method_rel_paths: list[str] = []
    compiled_manifests: list[dict[str, Any]] = []
    taxonomy_methods: dict[str, Any] = {}
    seen_caps: set[str] = set()

    for idx, raw_m in enumerate(raw_methods):
        where = f"methods[{idx}]"
        if not isinstance(raw_m, Mapping):
            raise ValueError(f"{where} must be a dict")
        cap_id = raw_m.get("capability_id")
        cap_ver = raw_m.get("version") if standalone_spec else raw_m.get("capability_version", "1")
        if not isinstance(cap_id, str) or not cap_id.strip():
            raise ValueError(f"{where}.capability_id must be a non-empty string")
        if type(cap_ver) is not str or not cap_ver.strip():
            raise ValueError(f"{where}.version must be a string (e.g. '1'), got {cap_ver!r}")
        cap_ref = f"{cap_id}@{cap_ver}"
        if cap_ref in seen_caps:
            raise ValueError(f"Duplicate capability {cap_ref!r} in GX_METHOD_SPEC")
        seen_caps.add(cap_ref)

        # Resolve script bytes (preserving original bytes untouched when co-located!)
        if "script" in raw_m:
            script_rel = _check_rel_posix(raw_m["script"], where=f"{where}.script")
            script_src = (src_dir / script_rel).resolve()
            if not script_src.is_file():
                raise FileNotFoundError(f"{where}.script not found: {script_rel}")
            if standalone_spec and script_src == src_path:
                raise ValueError(f"{where}.script must not reference the standalone declaration file itself")
            protected_sources.append(script_src)
            script_bytes = script_src.read_bytes()
            entry_rel = _check_rel_posix(raw_m.get("entry_script") or script_rel, where=f"{where}.entry_script")
        else:
            if standalone_spec:
                raise ValueError(f"{where}: multi-method spec requires 'script' relative path")
            script_bytes = src_path.read_bytes()
            entry_rel = _check_rel_posix(raw_m.get("entry_script") or f"scripts/{src_path.name}", where=f"{where}.entry_script")
        if not entry_rel.endswith(".py"):
            raise ValueError(f"{where}.entry_script must end with '.py', got {entry_rel!r}")
        script_sha = hashlib.sha256(script_bytes).hexdigest()
        if entry_rel in files and files[entry_rel] != script_bytes:
            raise ValueError(f"Conflicting script bytes for {entry_rel!r}")
        files[entry_rel] = script_bytes

        argv_template = _normalize_argv(raw_m, where=where)
        entry_doc: dict[str, Any] = {"argv_template": argv_template}
        for ek in ("cwd", "pythonpath", "launch_env"):
            if ek in raw_m:
                entry_doc[ek] = raw_m[ek]

        resources = dict(_DEFAULT_RESOURCES)
        if isinstance(raw_m.get("resources"), Mapping):
            resources.update(raw_m["resources"])

        outputs = _normalize_outputs(raw_m.get("outputs"), where=where)

        method_card = raw_m.get("method_card")
        if not isinstance(method_card, Mapping):
            raise ValueError(f"{where}.method_card must be a dict")

        applicable_domain: dict[str, Any] = dict(raw_m.get("applicable_domain") or {})
        raw_contract = raw_m.get("contract") if "contract" in raw_m else raw_m.get("method_contract")
        if raw_contract is not None:
            if not isinstance(raw_contract, Mapping):
                raise ValueError(f"{where}.contract must be a dict")
            applicable_domain["gx.method_contract/1"] = dict(raw_contract)
        else:
            applicable_domain.setdefault("gx.method_contract/1", {})

        licence = raw_m.get("licence") if "licence" in raw_m else raw_m.get("license", "MIT")
        licence_basis = raw_m.get("licence_basis") if "licence_basis" in raw_m else raw_m.get("license_basis", "bundled domain plugin")
        limitations = raw_m.get("limitations")
        if not isinstance(limitations, str) or not limitations.strip():
            raise ValueError(f"{where}.limitations must be a non-empty string")

        manifest_doc: dict[str, Any] = {
            "capability_id": cap_id,
            "version": cap_ver,
            "kind": str(raw_m.get("kind") or "SCIENTIFIC_TOOL"),
            "env_id": str(raw_m.get("env_id") or "control-plane-python"),
            "entry": entry_doc,
            "weights": list(raw_m.get("weights") or ()),
            "required_data": list(raw_m.get("required_data") or ()),
            "resources": resources,
            "outputs": outputs,
            "method_card": dict(method_card),
            "applicable_domain": applicable_domain,
            "source": {
                "path": f"{{harness}}/plugins/installed/{pkg_id}/{pkg_ver}/{entry_rel}",
                "sha256": script_sha,
            },
            "licence": licence,
            "licence_basis": licence_basis,
            "limitations": limitations,
        }
        if raw_m.get("parameter_defaults"):
            manifest_doc["parameter_defaults"] = dict(raw_m["parameter_defaults"])

        # Validate through GX's exact native bundle_problems (single source of truth!)
        bundle_for_check = {
            "manifest": manifest_doc,
            "entry_script": {
                "path": f"plugins/installed/{pkg_id}/{pkg_ver}/{entry_rel}",
                "sha256": script_sha,
                "artifact_ref": "gxa_000000000000000000",
            },
        }
        problems = cap_manifest.bundle_problems(bundle_for_check)
        if problems:
            raise ValueError(f"{cap_ref}: manifest validation failed: {'; '.join(problems)}")

        method_rel = f"methods/{cap_id}.json"
        if method_rel in files:
            raise ValueError(f"Duplicate method manifest path {method_rel!r}")
        files[method_rel] = _canonical_json_bytes({"manifest": manifest_doc, "entry_script": entry_rel})
        method_rel_paths.append(method_rel)
        compiled_manifests.append(manifest_doc)
        extensions.append({"id": cap_id, "contract": "capability", "version": cap_ver})

        if "taxonomy" in raw_m:
            if not isinstance(raw_m["taxonomy"], Mapping):
                raise ValueError(f"{where}.taxonomy must be a dict")
            taxonomy_methods[cap_ref] = dict(raw_m["taxonomy"])

    if "project" in spec and any(capability_contract.manifest_summary_projection(m) is not None for m in compiled_manifests):
        raise ValueError("Cannot declare both 'project' and 'summary_projection' on the same method")

    # Optional custom plugin.py hooks check (if standalone plugin_py provided)
    custom_plugin_rel = pkg_meta.get("plugin_py")
    if custom_plugin_rel is not None:
        custom_plugin_rel = _check_rel_posix(custom_plugin_rel, where="package.plugin_py")
        hooks_src = (src_dir / custom_plugin_rel).resolve()
        protected_sources.append(hooks_src)
        _validate_no_project_hook_conflict(compiled_manifests, hooks_src)
        files["plugin.py"] = hooks_src.read_bytes()
    else:
        files["plugin.py"] = _render_plugin_py(
            method_rel_paths,
            str(pkg_meta.get("plugin_docstring") or f"Compiled GX thin plugin {pkg_id}@{pkg_ver}."),
        )

    gx_plugin_doc: dict[str, Any] = {
        "id": pkg_id,
        "version": pkg_ver,
        "api_version": str(pkg_meta.get("api_version") or "1.0"),
        "kind": str(pkg_meta.get("kind") or "tool_provider"),
        "entrypoint": "plugin:register",
        "gx_compat": str(pkg_meta.get("gx_compat") or ">=3.0,<4.0"),
        "dependencies": list(pkg_meta.get("dependencies") or ()),
        "extensions": extensions,
        "description": pkg_desc,
    }
    if pkg_meta.get("labels"):
        gx_plugin_doc["labels"] = dict(pkg_meta["labels"])

    files["gx_plugin.json"] = _canonical_json_bytes(gx_plugin_doc)
    # Validate gx_plugin.json through GX's exact native parse_manifest!
    parse_manifest(files["gx_plugin.json"])

    if taxonomy_methods:
        files["catalog_taxonomy.json"] = _canonical_json_bytes({
            "schema": "gx.plugin_catalog_taxonomy/1",
            "methods": taxonomy_methods,
        })

    # Write compiled package ONLY into a new or empty output directory, never overlapping any source path/ancestor
    dest = Path(out_dir).resolve()
    for spath in protected_sources:
        if dest == spath or dest == spath.parent or dest in spath.parents:
            raise ValueError(f"Refusing to write compiled package into source directory or ancestor: {dest}")
    if dest.exists():
        if not dest.is_dir():
            raise FileExistsError(f"Output path exists and is not a directory: {dest}")
        if any(dest.iterdir()):
            raise FileExistsError(f"Output directory must be new or empty: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    for rel, data in sorted(files.items()):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    pkg_sha = digest_files(files)
    return {
        "id": pkg_id,
        "version": pkg_ver,
        "sha256": pkg_sha,
        "out_dir": str(dest),
        "files": sorted(files),
        "capabilities": [f"{e['id']}@{e['version']}" for e in extensions],
    }
