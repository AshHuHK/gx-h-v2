"""Tier 2 Draft Promoter (`2C-C4.6`) — pure-AST draft interface audit & lossless 1A spec scaffolder.

Build-time only (never imported by `gx_core/plugins/loader.py` or `gx_core/p0/` runtime).
- Reads a verified `gx.project_transform_draft/1` manifest and its sealed source script from workspace DB.
- Pure AST scan (`ast.parse`, zero execution):
  * Clean path (solely constant-key `INPUT_PATH_BY_ROLE["<role>"]` + `OUTPUT_PATH`, 1 role per slot,
    zero CLI option collisions with `--out` or duplicate flags, zero host globals/env/import-binding
    dependencies or module-scope `global`/`nonlocal`/`import *`/dunder deps):
    hoists leading `from __future__ import ...`, indents via `tokenize` preserving multiline string
    literals byte-for-byte, compile-only checks (`compile()` + AST string-literal equality) before
    writing, and emits a thin single-file `GX_METHOD_SPEC` CLI directly compilable by frozen
    `thin_compiler.py` plus an explicit `AUTHOR_REQUIRED` independent-controls TODO (NEVER copying
    old transform output!).
  * Any non-clean or non-lossless script:
    returns `status="MANUAL_ADAPTER_REQUIRED"` with an editable skeleton and checklist; NEVER auto-wraps,
    NEVER guesses rewrites, NEVER copies old outputs as known answers, and NEVER auto-installs.
"""
from __future__ import annotations

import ast
from contextlib import closing
import io
import json
from pathlib import Path
import pprint
import re
import sys
import tokenize
from typing import Any

from gx_core.p0 import project_drafts

PROMOTION_SCHEMA = "gx.promote_draft.report/1"
CONTROLS_TODO_SCHEMA = "gx.promote_draft.controls_todo/1"

_FORBIDDEN_HOST_GLOBALS = frozenset({
    "INPUTS",
    "INPUT_MAP",
    "INPUT_BY_NAME",
    "INPUT_BY_ROLE",
    "INPUT_DIR",
    "OUTPUT_DIR",
    "globals",
    "locals",
    "vars",
    "eval",
    "exec",
    "compile",
    "__import__",
})
_FORBIDDEN_MODULE_DUNDERS = frozenset({"__name__", "__file__", "__package__", "__spec__", "__builtins__"})
_FORBIDDEN_ATTRS = frozenset({"environ", "getenv", "putenv", "unsetenv", "argv", "import_module"})
_FORBIDDEN_IMPORT_FROM: dict[str, frozenset[str]] = {
    "os": frozenset({"environ", "getenv", "putenv", "unsetenv"}),
    "sys": frozenset({"argv", "modules", "path", "meta_path"}),
    "builtins": _FORBIDDEN_HOST_GLOBALS,
}
_DYNAMIC_MODULES = frozenset({"importlib", "runpy", "pkgutil"})
_RESERVED_CLI_FLAGS = frozenset({"out", "help"})
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    s = _SLUG_RE.sub("-", str(text).lower()).strip("-")
    return s or "promoted-method"


def _leading_future_nodes(tree: ast.Module) -> tuple[list[ast.ImportFrom], list[str]]:
    """Return leading `from __future__ import ...` statements (after optional docstring) and sorted features."""
    nodes: list[ast.ImportFrom] = []
    features: set[str] = set()
    idx = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        idx = 1
    while idx < len(tree.body):
        stmt = tree.body[idx]
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__" and stmt.level == 0:
            nodes.append(stmt)
            for alias in stmt.names:
                features.add(alias.name)
            idx += 1
        else:
            break
    return nodes, sorted(features)


def analyze_draft_script(
    script_code: str,
    declared_input_slots: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure-AST interface audit of a verified draft script (zero execution)."""
    blockers: list[dict[str, Any]] = []
    slot_roles: list[str] = []
    seen_cli_flags: dict[str, str] = {}
    for idx, slot in enumerate(declared_input_slots):
        roles = list(slot.get("roles") or ())
        if len(roles) != 1:
            blockers.append({
                "line": 0,
                "symbol": f"declared_input_slots[{idx}]",
                "reason": (
                    "zero_role_positional_slot" if len(roles) == 0 else "multi_role_aliased_slot"
                ),
            })
            continue
        role = roles[0]
        slot_roles.append(role)
        flag = role.replace("_", "-")
        if flag in _RESERVED_CLI_FLAGS:
            blockers.append({
                "line": 0,
                "symbol": role,
                "reason": f"cli_option_name_collision_with_{flag}",
            })
        elif flag in seen_cli_flags:
            blockers.append({
                "line": 0,
                "symbol": role,
                "reason": f"cli_option_name_collision_with_{seen_cli_flags[flag]}",
            })
        else:
            seen_cli_flags[flag] = role
    role_set = set(slot_roles)

    try:
        tree = ast.parse(script_code)
    except SyntaxError as exc:
        blockers.append({"line": exc.lineno or 0, "symbol": "<syntax>", "reason": f"syntax_error: {exc.msg}"})
        return {"clean": False, "blocking_reasons": blockers, "used_roles": [], "third_party_modules": [], "future_features": []}

    leading_futures, future_features = _leading_future_nodes(tree)
    leading_future_ids = {id(n) for n in leading_futures}

    parent_map: dict[ast.AST, ast.AST] = {}
    for p in ast.walk(tree):
        for child in ast.iter_child_nodes(p):
            parent_map[child] = p

    stdlib = sys.stdlib_module_names | {"builtins"}
    third_party: set[str] = set()
    used_roles: set[str] = set()
    uses_output_path = False

    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0) or 0
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in _DYNAMIC_MODULES:
                    blockers.append({"line": line, "symbol": top, "reason": "dynamic_import_module"})
                elif top not in stdlib:
                    third_party.add(top)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".", 1)[0] if mod else ""
            if mod == "__future__":
                if id(node) not in leading_future_ids:
                    blockers.append({"line": line, "symbol": "__future__", "reason": "non_leading_future_import"})
                continue
            for alias in node.names:
                if alias.name == "*":
                    blockers.append({"line": line, "symbol": f"{mod}.*", "reason": "star_import_not_clean_function_body"})
                elif top in _DYNAMIC_MODULES:
                    blockers.append({"line": line, "symbol": f"{top}.{alias.name}", "reason": "dynamic_import_module"})
                elif alias.name in _FORBIDDEN_IMPORT_FROM.get(top, ()):
                    blockers.append({"line": line, "symbol": f"{top}.{alias.name}", "reason": "host_env_or_dynamic_import_binding"})
            if top and top not in stdlib and top not in _DYNAMIC_MODULES:
                third_party.add(top)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            blockers.append({"line": line, "symbol": ",".join(node.names), "reason": "module_scope_binding_statement"})
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                if node.args[1].value in (_FORBIDDEN_ATTRS | _FORBIDDEN_HOST_GLOBALS):
                    blockers.append({"line": line, "symbol": f"getattr(..., {node.args[1].value!r})", "reason": "host_env_or_dynamic_attr"})
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            blockers.append({"line": line, "symbol": node.attr, "reason": "host_env_or_dynamic_attr"})
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_HOST_GLOBALS:
                blockers.append({"line": line, "symbol": node.id, "reason": "host_global_or_metadata_dependency"})
            elif node.id in _FORBIDDEN_MODULE_DUNDERS:
                blockers.append({"line": line, "symbol": node.id, "reason": "module_dunder_dependency"})
            elif node.id == "OUTPUT_PATH":
                if not isinstance(node.ctx, ast.Load):
                    blockers.append({"line": line, "symbol": "OUTPUT_PATH", "reason": "rebinding_output_path"})
                else:
                    uses_output_path = True
            elif node.id == "INPUT_PATH_BY_ROLE":
                if not isinstance(node.ctx, ast.Load):
                    blockers.append({"line": line, "symbol": "INPUT_PATH_BY_ROLE", "reason": "rebinding_input_path_by_role"})
                    continue
                parent = parent_map.get(node)
                if isinstance(parent, ast.Subscript) and parent.value is node and isinstance(parent.ctx, ast.Load):
                    sl = parent.slice
                    if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                        if sl.value in role_set:
                            used_roles.add(sl.value)
                        else:
                            blockers.append({"line": line, "symbol": f"INPUT_PATH_BY_ROLE[{sl.value!r}]", "reason": "undeclared_role_key"})
                    else:
                        blockers.append({"line": line, "symbol": "INPUT_PATH_BY_ROLE[...]", "reason": "dynamic_role_subscript"})
                else:
                    blockers.append({"line": line, "symbol": "INPUT_PATH_BY_ROLE", "reason": "non_subscript_host_dict_access"})

    if not uses_output_path:
        blockers.append({"line": 0, "symbol": "OUTPUT_PATH", "reason": "missing_output_path_reference"})
    missing_roles = sorted(role_set - used_roles)
    if missing_roles and not blockers:
        for mr in missing_roles:
            blockers.append({"line": 0, "symbol": mr, "reason": "declared_role_unused_in_script"})

    blockers.sort(key=lambda b: (b["line"], b["symbol"], b["reason"]))
    return {
        "clean": len(blockers) == 0,
        "blocking_reasons": blockers,
        "used_roles": sorted(used_roles),
        "third_party_modules": sorted(third_party),
        "future_features": future_features,
    }


def _strip_leading_futures_and_indent(script_code: str) -> tuple[list[str], str, list[str]]:
    """Hoist leading `from __future__ import ...` statements and indent body while preserving multiline literals."""
    tree = ast.parse(script_code)
    future_nodes, features = _leading_future_nodes(tree)
    future_lines: set[int] = set()
    for node in future_nodes:
        start = node.lineno
        end = node.end_lineno or node.lineno
        future_lines.update(range(start, end + 1))

    raw_lines = script_code.splitlines(keepends=True)
    kept_body = "".join(ln for idx, ln in enumerate(raw_lines, 1) if idx not in future_lines)
    if not kept_body.strip():
        return features, "    pass\n", []

    # Collect physical continuation lines inside multiline string / f-string tokens so we NEVER inject leading spaces!
    str_types = {tokenize.STRING}
    for name in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
        if hasattr(tokenize, name):
            str_types.add(getattr(tokenize, name))
    continuation_lines: set[int] = set()
    for tok in tokenize.generate_tokens(io.StringIO(kept_body).readline):
        if tok.type in str_types and tok.start[0] < tok.end[0]:
            continuation_lines.update(range(tok.start[0] + 1, tok.end[0] + 1))

    out_lines: list[str] = []
    for lineno, line in enumerate(kept_body.splitlines(keepends=True), 1):
        if lineno in continuation_lines or not line.strip():
            out_lines.append(line)
        else:
            out_lines.append("    " + line)
    indented = "".join(out_lines)
    if not indented.endswith("\n"):
        indented += "\n"

    orig_non_future = [s for s in tree.body if s not in future_nodes]
    orig_str_literals = [
        n.value
        for stmt in orig_non_future
        for n in ast.walk(stmt)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    return features, indented, orig_str_literals


def _verify_compiled_scaffold(src: str, filename: str, expected_str_literals: list[str]) -> str | None:
    """Compile-only check (zero execution) + exact AST string-literal preservation check."""
    try:
        compile(src, filename, "exec")
        gen_tree = ast.parse(src, filename=filename)
    except SyntaxError as exc:
        return f"generated_scaffold_syntax_error: {exc.msg}"
    fn = next((n for n in gen_tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_transform"), None)
    if fn is None:
        return "missing_run_transform_function"
    gen_str_literals = [
        n.value
        for stmt in fn.body
        for n in ast.walk(stmt)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    if gen_str_literals != expected_str_literals:
        return "multiline_or_string_literal_mismatch"
    return None


def _check_safe_out_dir(out_dir: Path, protected: tuple[Path, ...]) -> Path:
    out = out_dir.resolve()
    if out.exists():
        if not out.is_dir():
            raise ValueError(f"Output path {out} exists and is not a directory")
        if any(out.iterdir()):
            raise ValueError(f"Output directory {out} must be empty")
    for p in protected:
        rp = p.resolve()
        if out == rp or out in rp.parents or rp in out.parents:
            raise ValueError(f"Output directory {out} overlaps protected path {rp}")
    out.mkdir(parents=True, exist_ok=True)
    return out


def _output_kind_for_media(media_type: str) -> str:
    mt = str(media_type or "").lower().split(";", 1)[0].strip()
    if mt == "application/json":
        return "file:json_report"
    if mt in ("text/csv", "text/tab-separated-values"):
        return "file:table"
    if mt.startswith("text/"):
        return "file:text_report"
    return "file:binary_report"


def _render_1a_spec_dict(
    draft: dict[str, Any],
    *,
    plugin_id: str,
    capability_id: str,
    version: str,
    script_rel: str,
) -> dict[str, Any]:
    slots = draft["declared_input_slots"]
    args: list[str] = []
    source_roles: list[str] = []
    input_slots_contract: dict[str, dict[str, Any]] = {}
    for idx, slot in enumerate(slots):
        role = slot["roles"][0] if len(slot["roles"]) == 1 else f"input_{idx}"
        source_roles.append(role)
        args.extend([f"--{role.replace('_', '-')}", f"{{in.{role}}}"])
        if slot.get("object_type"):
            input_slots_contract[role] = {"object_type": slot["object_type"]}
    args.extend(["--out", "{out.dir}"])

    out_decl: dict[str, Any] = {
        "name": draft["output_filename"],
        "kind": _output_kind_for_media(draft["media_type"]),
        "media_type": draft["media_type"],
        "required": True,
        "nature": "analysis",
        "source_roles": source_roles,
    }
    output_slots_contract: dict[str, dict[str, Any]] = {}
    if draft.get("output_object_type"):
        output_slots_contract[draft["output_filename"]] = {"object_type": draft["output_object_type"]}

    contract_doc: dict[str, Any] = {}
    if input_slots_contract:
        contract_doc["input_slots"] = input_slots_contract
    if output_slots_contract:
        contract_doc["output_slots"] = output_slots_contract

    spec: dict[str, Any] = {
        "id": plugin_id,
        "version": version,
        "description": draft.get("description") or f"Promoted method scaffold from draft {draft['draft_id']}.",
        "capability_id": capability_id,
        "capability_version": "1",
        "entry_script": script_rel,
        "args": args,
        "outputs": [out_decl],
        "method_card": {
            "family": _slug(capability_id).replace("-", "_"),
            "mechanism": f"Promoted from verified project draft {draft['draft_id']} (source_identity={draft['source_identity_sha256'][:12]})",
            "objective": draft.get("description") or f"Deterministic computation promoted from project draft {draft['draft_id']}",
            "estimator": "deterministic_promoted_script",
            "training_data_lineage": f"none (promoted from verified script sha256={draft['script_sha256'][:16]})",
        },
        "limitations": (
            "Author-reviewed scaffold promoted from a verified project draft; verify domain scope and "
            "independent positive/negative controls prior to plugin admission."
        ),
        "licence": "Apache-2.0",
        "licence_basis": "workspace promoted plugin scaffold",
    }
    if contract_doc:
        spec["contract"] = contract_doc
    return spec


def _emit_manual_adapter(
    verified_draft: dict[str, Any],
    script_code: str,
    blockers: list[dict[str, Any]],
    controls_todo: dict[str, Any],
    out: Path,
    *,
    plug_id: str,
    cap_id: str,
    version: str,
) -> dict[str, Any]:
    spec_skeleton = _render_1a_spec_dict(
        verified_draft,
        plugin_id=plug_id,
        capability_id=cap_id,
        version=version,
        script_rel="job-scripts/manual_adapter_skeleton.py",
    )
    blocker_comments = "\n".join(
        f"#   - line {b['line']}: {b['symbol']} ({b['reason']})" for b in blockers
    )
    skeleton_src = (
        f'"""MANUAL_ADAPTER_REQUIRED skeleton for draft {verified_draft["draft_id"]}.\n\n'
        f"This draft was NOT auto-wrapped because AST inspection found host-global, metadata, or non-lossless dependencies.\n"
        f'"""\n'
        f"# Blocking AST findings:\n"
        f"{blocker_comments}\n\n"
        f"GX_METHOD_SPEC = {pprint.pformat(spec_skeleton, indent=4, width=100, sort_dicts=False)}\n\n"
        f"# TODO(manual-adapter): Replace host-global/metadata dependencies from source_draft_reference.py\n"
        f"# with explicit CLI arguments and add independent known-answer fixtures before `plugin compile`.\n"
    )
    skel_path = out / "manual_adapter_skeleton.py"
    ref_path = out / "source_draft_reference.py"
    checklist_path = out / "MANUAL_ADAPTER_CHECKLIST.json"
    skel_path.write_text(skeleton_src, encoding="utf-8")
    ref_path.write_text(script_code, encoding="utf-8")
    checklist = {
        "schema": PROMOTION_SCHEMA,
        "status": "MANUAL_ADAPTER_REQUIRED",
        "draft_id": verified_draft["draft_id"],
        "draft_sha256": verified_draft["draft_sha256"],
        "source_identity_sha256": verified_draft["source_identity_sha256"],
        "script_sha256": verified_draft["script_sha256"],
        "blocking_reasons": blockers,
        "required_adapter_changes": [
            f"Resolve line {b['line']} `{b['symbol']}` ({b['reason']}) into explicit CLI arguments or manifest metadata."
            for b in blockers
        ],
        "independent_controls_todo": controls_todo,
        "skeleton_path": str(skel_path),
        "source_reference_path": str(ref_path),
        "auto_wrapped": False,
        "auto_installed": False,
    }
    checklist_path.write_text(json.dumps(checklist, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return checklist


def promote_draft(
    conn,
    draft_path: Path,
    out_dir: Path,
    *,
    plugin_id: str | None = None,
    capability_id: str | None = None,
    version: str = "1.0.0",
) -> dict[str, Any]:
    """Audit a verified project draft and emit either a compile-verified 1A CLI or MANUAL_ADAPTER_REQUIRED."""
    draft_file = Path(draft_path).resolve()
    raw = json.loads(draft_file.read_text(encoding="utf-8"))
    draft = project_drafts.validate_draft(raw, expected_sha256=raw.get("draft_sha256"))
    verified_draft, script_code = project_drafts.verify_grant(
        conn, draft, target_project=draft["source_project"], target_run_id=None, as_of=None
    )
    audit = analyze_draft_script(script_code, verified_draft["declared_input_slots"])

    slug = _slug(capability_id or verified_draft["draft_id"])
    cap_id = capability_id or slug
    plug_id = plugin_id or f"org.gx.promoted.{slug}"
    out = _check_safe_out_dir(out_dir, (draft_file,))

    roles = [
        (s["roles"][0] if len(s.get("roles") or ()) == 1 else f"input_{idx}")
        for idx, s in enumerate(verified_draft["declared_input_slots"])
    ]
    role_placeholders = {r: f"<AUTHOR_SUPPLY_{r.upper()}_FILE>" for r in roles}
    controls_todo = {
        "schema": CONTROLS_TODO_SCHEMA,
        "known_answer_status": "AUTHOR_REQUIRED",
        "source_output_excluded": True,
        "draft_sha256": verified_draft["draft_sha256"],
        "required_controls": [
            "Supply at least one independent `positive` control AND one independent `negative` control (both MUST exit 0 and write JSON `output` checked by numerical `checks` with externally derived known answers; NEVER reuse prior transform output).",
            "Optionally supply an `error` control verifying non-zero exit with `expected_error.stderr_contains` (do NOT include `output` or `checks` on `error` cases, and do NOT substitute `error` for the required `negative` numerical control).",
            "Run `gx-p0 plugin compile <spec.py> --out <pkg>` and `gx-p0 plugin admit <pkg> --sha256 <sha> --fixtures <fixtures.json>` after filling independent paths and expected values.",
        ],
        "fixtures_template": {
            "schema": "gx.plugin-fixtures/1",
            "capability": f"{cap_id}@1",
            "cases": [
                {
                    "id": "positive_ref",
                    "control": "positive",
                    "inputs": dict(role_placeholders),
                    "parameters": {},
                    "output": verified_draft["output_filename"],
                    "checks": [
                        {
                            "pointer": "/<AUTHOR_JSON_POINTER>",
                            "expected": "<AUTHOR_INDEPENDENT_NUMBER>",
                            "abs_tol": 0.0,
                        }
                    ],
                },
                {
                    "id": "negative_ref",
                    "control": "negative",
                    "inputs": dict(role_placeholders),
                    "parameters": {},
                    "output": verified_draft["output_filename"],
                    "checks": [
                        {
                            "pointer": "/<AUTHOR_JSON_POINTER>",
                            "expected": "<AUTHOR_INDEPENDENT_NUMBER>",
                            "abs_tol": 0.0,
                        }
                    ],
                },
                {
                    "id": "malformed_error_optional",
                    "control": "error",
                    "inputs": dict(role_placeholders),
                    "parameters": {},
                    "expected_error": {
                        "stderr_contains": "<AUTHOR_EXPECTED_DIAGNOSTIC>"
                    },
                },
            ],
        },
    }

    if audit["clean"]:
        script_name = f"{slug.replace('-', '_')}.py"
        spec_dict = _render_1a_spec_dict(
            verified_draft,
            plugin_id=plug_id,
            capability_id=cap_id,
            version=version,
            script_rel=f"job-scripts/{script_name}",
        )
        arg_lines = "\n".join(
            f"    parser.add_argument('--{r.replace('_', '-')}', dest={r!r}, required=True, type=Path)"
            for r in roles
        )
        role_map_lines = ", ".join(f"{r!r}: str(getattr(args, {r!r}).resolve())" for r in roles)
        hoisted_futures, indented_body, orig_strs = _strip_leading_futures_and_indent(script_code)
        future_block = ("".join(f"from __future__ import {feat}\n" for feat in hoisted_futures) + "\n") if hoisted_futures else ""
        src = (
            f'"""Promoted 1A plugin source from verified project draft {verified_draft["draft_id"]}."""\n'
            f"{future_block}"
            f"import argparse\n"
            f"from pathlib import Path\n\n"
            f"GX_METHOD_SPEC = {pprint.pformat(spec_dict, indent=4, width=100, sort_dicts=False)}\n\n\n"
            f"def _run_transform(INPUT_PATH_BY_ROLE, OUTPUT_PATH):\n"
            f"{indented_body}\n\n"
            f"def main():\n"
            f"    parser = argparse.ArgumentParser(description='Promoted GX method CLI')\n"
            f"{arg_lines}\n"
            f"    parser.add_argument('--out', required=True, type=Path)\n"
            f"    args = parser.parse_args()\n"
            f"    args.out.mkdir(parents=True, exist_ok=True)\n"
            f"    input_paths = {{{role_map_lines}}}\n"
            f"    output_path = str((args.out / {verified_draft['output_filename']!r}).resolve())\n"
            f"    _run_transform(input_paths, output_path)\n\n\n"
            f"if __name__ == '__main__':\n"
            f"    main()\n"
        )
        spec_path = out / script_name
        # Compile-only + AST string-literal equivalence gate BEFORE writing (fail-closed -> MANUAL_ADAPTER_REQUIRED)
        if err := _verify_compiled_scaffold(src, str(spec_path), orig_strs):
            return _emit_manual_adapter(
                verified_draft,
                script_code,
                [{"line": 0, "symbol": script_name, "reason": err}],
                controls_todo,
                out,
                plug_id=plug_id,
                cap_id=cap_id,
                version=version,
            )
        spec_path.write_text(src, encoding="utf-8")
        (out / "fixtures_todo.json").write_text(json.dumps(controls_todo, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report = {
            "schema": PROMOTION_SCHEMA,
            "status": "SCAFFOLDED_1A",
            "draft_id": verified_draft["draft_id"],
            "draft_sha256": verified_draft["draft_sha256"],
            "source_identity_sha256": verified_draft["source_identity_sha256"],
            "script_sha256": verified_draft["script_sha256"],
            "spec_path": str(spec_path),
            "controls_todo_path": str(out / "fixtures_todo.json"),
            "third_party_modules": audit["third_party_modules"],
            "auto_wrapped": False,
            "auto_installed": False,
        }
        (out / "promotion_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return report

    return _emit_manual_adapter(
        verified_draft,
        script_code,
        audit["blocking_reasons"],
        controls_todo,
        out,
        plug_id=plug_id,
        cap_id=cap_id,
        version=version,
    )


def add_command(actions) -> None:
    prom = actions.add_parser("promote-draft", help="Scaffold a 1A spec or MANUAL_ADAPTER_REQUIRED report from a verified draft")
    prom.add_argument("draft", type=Path, help="Exported gx.project_transform_draft/1 JSON manifest")
    prom.add_argument("--state", required=True, type=Path, help="Workspace state directory containing the sealed source run")
    prom.add_argument("--out", required=True, type=Path, help="New or empty output directory")
    prom.add_argument("--plugin-id", default=None)
    prom.add_argument("--capability-id", default=None)
    prom.add_argument("--version", default="1.0.0")


def promote_draft_cli(args) -> dict[str, Any]:
    from gx_core.p0.cli import existing_db
    with closing(existing_db(args.state.expanduser().resolve(), readonly=True)) as conn:
        return promote_draft(
            conn,
            args.draft,
            args.out,
            plugin_id=args.plugin_id,
            capability_id=args.capability_id,
            version=args.version,
        )
