"""Tier 2 Draft Promoter (`2C-C4.6`) — pure-AST draft interface audit & 1A spec scaffolder.

Build-time only (never imported by `gx_core/plugins/loader.py` or `gx_core/p0/` runtime).
- Reads a verified `gx.project_transform_draft/1` manifest and its sealed source script from workspace DB.
- Pure AST scan (`ast.parse`, zero execution):
  * Clean path (solely constant-key `INPUT_PATH_BY_ROLE["<role>"]` + `OUTPUT_PATH`, 1 role per slot,
    zero `INPUTS`/`INPUT_BY_NAME`/`INPUT_MAP`/`INPUT_BY_ROLE`/`INPUT_DIR`/`OUTPUT_DIR`/host globals/dynamic I/O):
    emits a thin single-file `GX_METHOD_SPEC` CLI directly compilable by frozen `thin_compiler.py`
    plus an explicit `AUTHOR_REQUIRED` independent-controls TODO (NEVER copying old transform output!).
  * Any host-global, metadata, multi-role, zero-role, or dynamic-access script:
    returns `status="MANUAL_ADAPTER_REQUIRED"` with an editable skeleton and checklist; NEVER auto-wraps,
    NEVER guesses rewrites, NEVER copies old outputs as known answers, and NEVER auto-installs.
"""
from __future__ import annotations

import ast
from contextlib import closing
import json
from pathlib import Path
import pprint
import re
import sys
import textwrap
from typing import Any

from gx_core.domain import ids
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
_FORBIDDEN_ATTRS = frozenset({"environ", "getenv", "argv", "import_module"})
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    s = _SLUG_RE.sub("-", str(text).lower()).strip("-")
    return s or "promoted-method"


def analyze_draft_script(
    script_code: str,
    declared_input_slots: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure-AST interface audit of a verified draft script (zero execution)."""
    blockers: list[dict[str, Any]] = []
    slot_roles: list[str] = []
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
        else:
            slot_roles.append(roles[0])
    role_set = set(slot_roles)

    try:
        tree = ast.parse(script_code)
    except SyntaxError as exc:
        blockers.append({"line": exc.lineno or 0, "symbol": "<syntax>", "reason": f"syntax_error: {exc.msg}"})
        return {"clean": False, "blocking_reasons": blockers, "used_roles": [], "third_party_modules": []}

    # Track parent of every AST node so we can verify INPUT_PATH_BY_ROLE is ONLY used in constant-key Subscript[Load]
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
                if top == "importlib":
                    blockers.append({"line": line, "symbol": "importlib", "reason": "dynamic_import_module"})
                elif top not in stdlib:
                    third_party.add(top)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".", 1)[0]
            if top == "importlib":
                blockers.append({"line": line, "symbol": "importlib", "reason": "dynamic_import_module"})
            elif top not in stdlib:
                third_party.add(top)
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            blockers.append({"line": line, "symbol": node.attr, "reason": "host_env_or_dynamic_attr"})
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_HOST_GLOBALS:
                blockers.append({"line": line, "symbol": node.id, "reason": "host_global_or_metadata_dependency"})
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
    }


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


def promote_draft(
    conn,
    draft_path: Path,
    out_dir: Path,
    *,
    plugin_id: str | None = None,
    capability_id: str | None = None,
    version: str = "1.0.0",
) -> dict[str, Any]:
    """Audit a verified project draft and emit either a 1A spec CLI or a MANUAL_ADAPTER_REQUIRED report."""
    draft_file = Path(draft_path).resolve()
    raw = json.loads(draft_file.read_text(encoding="utf-8"))
    draft = project_drafts.validate_draft(raw, expected_sha256=raw.get("draft_sha256"))
    # Verify sealed source script from workspace DB (live revocation enforced!)
    verified_draft, script_code = project_drafts.verify_grant(
        conn, draft, target_project=draft["source_project"], target_run_id=None, as_of=None
    )
    audit = analyze_draft_script(script_code, verified_draft["declared_input_slots"])

    slug = _slug(capability_id or verified_draft["draft_id"])
    cap_id = capability_id or slug
    plug_id = plugin_id or f"org.gx.promoted.{slug}"
    out = _check_safe_out_dir(out_dir, (draft_file,))

    controls_todo = {
        "schema": CONTROLS_TODO_SCHEMA,
        "known_answer_status": "AUTHOR_REQUIRED",
        "source_output_excluded": True,
        "draft_sha256": verified_draft["draft_sha256"],
        "required_controls": [
            "Supply at least one independent positive numerical/structural fixture with externally derived known answers (NEVER reuse prior transform output).",
            "Supply at least one negative/out-of-scope fixture verifying honest non-zero exit or refusal.",
            "Run `gx-p0 plugin compile <spec.py> --out <pkg>` and `gx-p0 plugin admit <pkg> --sha256 <sha> --fixtures <fixtures.json>` after author review.",
        ],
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
        roles = [s["roles"][0] for s in verified_draft["declared_input_slots"]]
        arg_lines = "\n".join(
            f"    parser.add_argument('--{r.replace('_', '-')}', dest={r!r}, required=True, type=Path)"
            for r in roles
        )
        role_map_lines = ", ".join(f"{r!r}: str(getattr(args, {r!r}).resolve())" for r in roles)
        indented_body = textwrap.indent(script_code.rstrip() + "\n", "    ")
        src = (
            f'"""Promoted 1A plugin source from verified project draft {verified_draft["draft_id"]}."""\n'
            f"from __future__ import annotations\n\n"
            f"import argparse\n"
            f"from pathlib import Path\n\n"
            f"GX_METHOD_SPEC = {pprint.pformat(spec_dict, indent=4, width=100, sort_dicts=False)}\n\n\n"
            f"def _run_transform(INPUT_PATH_BY_ROLE: dict[str, str], OUTPUT_PATH: str) -> None:\n"
            f"{indented_body}\n\n"
            f"def main() -> None:\n"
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

    # Non-clean path -> MANUAL_ADAPTER_REQUIRED (NEVER auto-wrap or guess!)
    spec_skeleton = _render_1a_spec_dict(
        verified_draft,
        plugin_id=plug_id,
        capability_id=cap_id,
        version=version,
        script_rel="job-scripts/manual_adapter_skeleton.py",
    )
    blocker_comments = "\n".join(
        f"#   - line {b['line']}: {b['symbol']} ({b['reason']})" for b in audit["blocking_reasons"]
    )
    skeleton_src = (
        f'"""MANUAL_ADAPTER_REQUIRED skeleton for draft {verified_draft["draft_id"]}.\n\n'
        f"This draft was NOT auto-wrapped because AST inspection found host-global, metadata, or non-clean I/O dependencies.\n"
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
        "blocking_reasons": audit["blocking_reasons"],
        "required_adapter_changes": [
            f"Resolve line {b['line']} `{b['symbol']}` ({b['reason']}) into explicit CLI arguments or manifest metadata."
            for b in audit["blocking_reasons"]
        ],
        "independent_controls_todo": controls_todo,
        "skeleton_path": str(skel_path),
        "source_reference_path": str(ref_path),
        "auto_wrapped": False,
        "auto_installed": False,
    }
    checklist_path.write_text(json.dumps(checklist, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return checklist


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
