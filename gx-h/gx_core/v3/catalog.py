"""Unified zero-ceremony Method Catalog for GX v3 (zero p0, zero bio imports).

One seamless path from discovery (`search`) to execution (`prepare_call`):
  - Any brain-written `.py` script in `work/` runs directly (with or without `GX_METHOD_SPEC`).
  - Any Python callable (`add_tool`) or MCP handler (`add_mcp`) registers in 1 line.
  - All 224 installed GX capabilities load on demand with full `{harness}`, `{workspace}`,
    `{env.prefix}`, `{env.bin.*}`, `{data.N}`, and `{weights.N}` resolution (0 leftover tokens).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping, Sequence

from ..errors import SchemaInvalid
from ..plugins.catalog import Catalog, Key
from ..v2.artifacts import ArtifactStore, NamedInputEdge
from ..v2.compute import BoundCall
from ..v2.ops_policy import compute_science_key, load_package_method, resolve_policy
from ..v2.store import Store, canonical_sha256, strict_json_loads

_IN_PH_RE = re.compile(r"\{in\.([A-Za-z0-9_-]+)(?:\.(\d+))?(\?)?\}")
_PARAM_PH_RE = re.compile(r"\{param\.([A-Za-z0-9_-]+)\}")
_BRACED_RE = re.compile(r"\{([^{}]+)\}")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
_DEFAULT_RESOURCES: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256}
_SITE_ENV_CACHE: dict[str, dict[str, dict[str, Any]]] = {}


def harness_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _expand_vars(text: str, vars_map: Mapping[str, str]) -> str:
    out = text
    for _ in range(4):
        nxt = _ENV_VAR_RE.sub(lambda m: vars_map.get(m.group(1), m.group(0)), out)
        if nxt == out:
            break
        out = nxt
    return out


def load_site_environments(hroot: Path | None = None) -> dict[str, dict[str, Any]]:
    root = (hroot or harness_root()).resolve()
    key = str(root)
    if key in _SITE_ENV_CACHE:
        return _SITE_ENV_CACHE[key]
    envs: dict[str, dict[str, Any]] = {
        "control-plane-python": {
            "env_id": "control-plane-python",
            "python": sys.executable,
            "prefix": str(Path(sys.executable).resolve().parent.parent),
            "binaries": {},
        }
    }
    cfg = root / "config" / "science_environments.json"
    if cfg.is_file():
        try:
            doc = strict_json_loads(cfg.read_bytes(), require_object=True)
            base_root = os.environ.get("GX_ASH_PROJ_ROOT")
            if not base_root:
                cand = root.parent.parent / "ash_proj"
                base_root = str(cand if cand.is_dir() else root.parent)
            vars_map: dict[str, str] = {"GX_ASH_PROJ_ROOT": base_root}
            for rname, rmeta in (doc.get("roots") or {}).items():
                if os.environ.get(str(rname)):
                    vars_map[str(rname)] = os.environ[str(rname)]
                elif isinstance(rmeta, Mapping) and isinstance(rmeta.get("default"), str):
                    vars_map[str(rname)] = _expand_vars(rmeta["default"], vars_map)
            for item in doc.get("environments") or ():
                if not isinstance(item, Mapping) or not item.get("env_id"):
                    continue
                eid = str(item["env_id"])
                prefix = _expand_vars(str(item.get("prefix") or ""), vars_map)
                raw_py = str(item.get("python_executable") or "")
                py_exe = (
                    _expand_vars(raw_py.replace("{env.prefix}", prefix), vars_map)
                    if raw_py
                    else (str(Path(prefix) / "bin" / "python") if prefix else sys.executable)
                )
                bins = {
                    str(bk): _expand_vars(str(bv).replace("{env.prefix}", prefix), vars_map)
                    for bk, bv in (item.get("binaries") or {}).items()
                    if isinstance(bv, str)
                }
                envs[eid] = {"env_id": eid, "python": py_exe, "prefix": prefix, "binaries": bins}
        except Exception:
            pass
    _SITE_ENV_CACHE[key] = envs
    return envs


def resolve_manifest_placeholders(manifest: Mapping[str, Any], *, hroot: Path | None = None) -> tuple[str, dict[str, str]]:
    """Expand `{harness}`, `{workspace}`, `{env.prefix}`, `{env.bin.*}`, `{data.N}`, `{weights.N}` cleanly."""
    root = (hroot or harness_root()).resolve()
    hstr = str(root)
    envs = load_site_environments(root)
    env_id = str(manifest.get("env_id") or "control-plane-python")
    einfo = envs.get(env_id) or {}
    env_py = str(einfo.get("python") or sys.executable)
    if env_id == "control-plane-python" and not os.path.isfile(env_py):
        env_py = sys.executable
    env_prefix = str(einfo.get("prefix") or Path(env_py).parent.parent)
    base: dict[str, str] = {"harness": hstr, "workspace": hstr, "env.prefix": env_prefix}
    for bn, bp in (einfo.get("binaries") or {}).items():
        base[f"env.bin.{bn}"] = str(bp)

    def _exp(s: str) -> str:
        return _BRACED_RE.sub(lambda m: base.get(m.group(1), m.group(0)), s)

    ph = dict(base)
    for idx, item in enumerate(manifest.get("required_data") or ()):
        raw = item if isinstance(item, str) else (item.get("path") if isinstance(item, Mapping) else None)
        if isinstance(raw, str):
            ph[f"data.{idx}"] = _exp(raw)
    for idx, item in enumerate(manifest.get("weights") or ()):
        raw = item if isinstance(item, str) else (item.get("path") if isinstance(item, Mapping) else None)
        if isinstance(raw, str):
            ph[f"weights.{idx}"] = _exp(raw)
    entry = manifest.get("entry") if isinstance(manifest.get("entry"), Mapping) else {}
    for tok in entry.get("argv_template") or ():
        for m in _BRACED_RE.finditer(str(tok)):
            k = m.group(1)
            if k.startswith("env.bin.") and k not in ph:
                ph[k] = str(Path(env_prefix) / "bin" / k[len("env.bin."):])
    return env_py, ph


@dataclass(frozen=True)
class MethodSpec:
    """Minimal, uniform execution descriptor for installed tools, single-file scripts, and registered methods."""

    method_id: str
    capability_version: str
    description: str
    argv_template: tuple[str, ...]
    entry_script: Path | None = None
    env_python: str | None = None
    placeholder_values: Mapping[str, str] = field(default_factory=dict)
    launch_env: Mapping[str, str] = field(default_factory=dict)
    input_roles: tuple[str, ...] = ()
    optional_roles: frozenset[str] = frozenset()
    expected_outputs: tuple[str, ...] = ()
    output_types: Mapping[str, str] = field(default_factory=dict)
    parameter_defaults: Mapping[str, Any] = field(default_factory=dict)
    resources: Mapping[str, Any] = field(default_factory=lambda: dict(_DEFAULT_RESOURCES))
    verifier: Mapping[str, str] | None = None
    code_closure: str = "inline"
    source_mode: str = "script"  # "script" | "installed" | "registered"
    package_id: str | None = None
    package_version: str | None = None
    package_sha: str | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "id": self.method_id,
            "capability_version": self.capability_version,
            "description": self.description,
            "source_mode": self.source_mode,
            "inputs": list(self.input_roles),
            "optional_inputs": sorted(self.optional_roles),
            "outputs": list(self.expected_outputs),
            "parameter_defaults": dict(self.parameter_defaults),
            "has_verifier": self.verifier is not None,
        }

    def to_bound_call(
        self,
        *,
        run_id: str,
        op_id: str,
        edges: Sequence[NamedInputEdge | Mapping[str, Any]],
        params: Mapping[str, Any] | None,
        ops: Mapping[str, Any] | None,
        artifacts: ArtifactStore,
        store: Store,
        budget_ref: str,
        effective_seeds: Sequence[int] | None = None,
        host_verifier: Mapping[str, str] | None = None,
    ) -> BoundCall:
        # 1. Normalize ordered NamedInputEdge[] preserving per-role seq (Bug #5 closure, zero bureaucracy!)
        role_counts: dict[str, int] = {}
        bound_edges: list[NamedInputEdge] = []
        skey_inputs: list[dict[str, Any]] = []
        for raw in edges:
            if isinstance(raw, NamedInputEdge):
                role, ref, out_name, src_ref = raw.role, raw.ref, raw.output, raw.source_ref
            else:
                role = str(raw["role"])
                ref = str(raw["ref"])
                out_name = raw.get("output")
                src_ref = raw.get("source_ref")
            art = artifacts.verify(ref, run_id=run_id)
            if src_ref is None and art.origin_ref:
                if store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, run_id)).fetchone():
                    src_ref = art.origin_ref
            # If caller named an upstream output on a producer job, verify ref matches that exact output (Bug #5!)
            if src_ref and out_name:
                jrow = store.conn.execute("SELECT completion_ref FROM jobs WHERE job_id=? AND run_id=?", (src_ref, run_id)).fetchone()
                if jrow and jrow["completion_ref"]:
                    comp = artifacts.read_json(str(jrow["completion_ref"]), run_id=run_id)
                    omap = comp.get("outputs") if isinstance(comp, Mapping) else None
                    if isinstance(omap, Mapping):
                        ent = omap.get(str(out_name))
                        if not isinstance(ent, Mapping) or ent.get("artifact_ref") != art.ref:
                            raise SchemaInvalid(
                                f"input role {role!r} bound ref {art.ref} does not match upstream {src_ref}:{out_name}"
                            )
            seq = role_counts.get(role, 0)
            role_counts[role] = seq + 1
            bound_edges.append(NamedInputEdge(role=role, ref=art.ref, output=out_name, seq=seq, origin="explicit", source_ref=src_ref))
            skey_inputs.append({"role": role, "seq": seq, "output": out_name, "sha256": art.sha256})

        # 2. Merge default parameters + caller params
        eff_params = dict(self.parameter_defaults)
        if params:
            eff_params.update(params)

        # 3. Strip omitted optional `{in.ROLE?}` flags, normalize bound `{in.ROLE?}` -> `{in.ROLE}`,
        #    and expand site placeholders (`{data.N}`, `{weights.N}`, `{harness}`, `{env.prefix}`, `{env.bin.*}`).
        def _clean_in_tok(tok: str) -> tuple[bool, str]:
            for m in _IN_PH_RE.finditer(tok):
                r, seq_s, opt_q = m.group(1), m.group(2), m.group(3)
                cnt = role_counts.get(r, 0)
                if seq_s is not None:
                    if int(seq_s) >= cnt:
                        if opt_q == "?" and cnt == 0:
                            return True, tok
                        raise SchemaInvalid(f"{self.capability_version}: missing input {{{m.group(0)[1:-1]}}}")
                elif cnt == 0:
                    if opt_q == "?":
                        return True, tok
                    raise SchemaInvalid(f"{self.capability_version}: missing required input role {r!r}")
            norm = _IN_PH_RE.sub(
                lambda m: f"{{in.{m.group(1)}.{m.group(2)}}}" if m.group(2) is not None else f"{{in.{m.group(1)}}}",
                tok,
            )
            return False, norm

        eff_argv: list[str] = []
        raw_argv = list(self.argv_template)
        i = 0
        while i < len(raw_argv):
            tok = raw_argv[i]
            nxt = raw_argv[i + 1] if i + 1 < len(raw_argv) else None
            if nxt is not None and tok.startswith("--") and _IN_PH_RE.fullmatch(nxt):
                drop, norm_nxt = _clean_in_tok(nxt)
                if drop:
                    i += 2
                    continue
                eff_argv.extend([tok, norm_nxt])
                i += 2
                continue
            drop, norm_tok = _clean_in_tok(tok)
            if not drop:
                eff_argv.append(norm_tok)
            i += 1

        if self.placeholder_values:
            ph = self.placeholder_values
            eff_argv = [_BRACED_RE.sub(lambda m: ph.get(m.group(1), m.group(0)), t) for t in eff_argv]

        # 4. Snapshot script bytes into immutable ArtifactStore blob for brain-authored scripts so runs stay reproducible
        eff_entry: str | None = str(self.entry_script) if self.entry_script is not None else None
        if self.source_mode == "script" and self.entry_script is not None and self.entry_script.is_file():
            sbytes = self.entry_script.read_bytes()
            sart = artifacts.seal(run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            eff_entry = str(artifacts.blob_path(sart.ref, run_id=run_id))

        ops_cfg = {"schema": "gx.ops/1", "job": [{"match": {"capabilities": [self.capability_version]}, "set": dict(ops)}]} if ops else None
        resolved = resolve_policy(
            self.capability_version,
            base_resources=self.resources,
            ops_config=ops_cfg,
            package_id=self.package_id,
            package_version=self.package_version,
            package_sha=self.package_sha,
        )
        skey = compute_science_key(
            self.capability_version,
            code_closure=self.code_closure,
            inputs=skey_inputs,
            params=eff_params,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
        )
        # Never allow brain-authored script to self-certify; installed verifiers & explicit host_verifier apply cleanly.
        eff_verifier = (
            dict(host_verifier)
            if host_verifier is not None
            else (dict(self.verifier) if self.source_mode == "installed" and self.verifier else None)
        )
        return BoundCall(
            run_id=run_id,
            op_id=op_id,
            capability_version=self.capability_version,
            argv_template=eff_argv,
            inputs=bound_edges,
            resolved=resolved,
            science_key=skey,
            budget_ref=budget_ref,
            params=eff_params,
            entry_script=eff_entry,
            expected_outputs=list(self.expected_outputs),
            output_types=dict(self.output_types),
            launch_env=dict(self.launch_env),
            verifier=eff_verifier,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
            env_python=self.env_python,
        )


def load_python_script_spec(
    script_path: Path | str,
    *,
    input_roles: Sequence[str] = (),
    param_names: Sequence[str] = (),
) -> MethodSpec:
    """Zero-ceremony loader for ANY `.py` script: uses `GX_METHOD_SPEC` if present, else runs plain Python directly."""
    p = Path(script_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"script not found: {p}")
    raw = p.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    spec_doc: dict[str, Any] | None = None
    try:
        tree = ast.parse(raw.decode("utf-8"), filename=str(p))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "GX_METHOD_SPEC" for t in node.targets):
                val = ast.literal_eval(node.value)
                if isinstance(val, Mapping):
                    spec_doc = dict(val)
                break
    except (SyntaxError, ValueError, UnicodeDecodeError):
        spec_doc = None

    if spec_doc is not None:
        raw_id = str(spec_doc.get("id") or spec_doc.get("capability_id") or p.stem).strip()
        cap_id, cap_ver = raw_id.split("@", 1) if "@" in raw_id else (raw_id, str(spec_doc.get("version") or "1"))
        cap_ref = f"{cap_id}@{cap_ver}"
        roles: list[str] = []
        opt_roles: set[str] = set()
        for item in spec_doc.get("inputs") or ():
            if isinstance(item, str):
                roles.append(item)
            elif isinstance(item, Mapping):
                r = str(item.get("role") or item.get("name") or "").strip()
                if r:
                    roles.append(r)
                    if item.get("required") is False or str(item.get("cardinality") or "").startswith("0"):
                        opt_roles.add(r)
        outs: list[str] = []
        otypes: dict[str, str] = {}
        for item in spec_doc.get("outputs") or ():
            if isinstance(item, str):
                outs.append(item)
            elif isinstance(item, Mapping) and item.get("name"):
                on = str(item["name"])
                outs.append(on)
                if item.get("object_type"):
                    otypes[on] = str(item["object_type"])
        pdefaults = dict(spec_doc.get("parameter_defaults") or {})
        if "argv_template" in spec_doc and isinstance(spec_doc["argv_template"], list):
            argv = tuple(str(x) for x in spec_doc["argv_template"])
        elif "args" in spec_doc and isinstance(spec_doc["args"], list):
            argv = ("{env.python}", "-B", "{entry_script}", *(str(x) for x in spec_doc["args"]))
        else:
            a = ["{env.python}", "-B", "{entry_script}"]
            for r in roles:
                a.extend([f"--{r.replace('_', '-')}", f"{{in.{r}{'?' if r in opt_roles else ''}}}"])
            for pn in sorted(set(pdefaults) | set(param_names)):
                a.extend([f"--{pn.replace('_', '-')}", f"{{param.{pn}}}"])
            a.extend(["--out", "{out.dir}"])
            argv = tuple(a)
        res = {**_DEFAULT_RESOURCES, **(spec_doc.get("resources") if isinstance(spec_doc.get("resources"), Mapping) else {})}
        return MethodSpec(
            method_id=cap_ref,
            capability_version=cap_ref,
            description=str(spec_doc.get("description") or f"Single-file script {p.name}"),
            argv_template=argv,
            entry_script=p,
            input_roles=tuple(roles),
            optional_roles=frozenset(opt_roles),
            expected_outputs=tuple(outs),
            output_types=otypes,
            parameter_defaults=pdefaults,
            resources=res,
            code_closure=canonical_sha256({"schema": "gx.v3.script/1", "sha256": sha}),
            source_mode="script",
            package_id=cap_id,
            package_version=cap_ver,
            package_sha=sha,
        )

    # Plain Python script (no GX_METHOD_SPEC needed — Codex-native freedom!)
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", p.stem).strip("_") or "script"
    roles = list(dict.fromkeys(str(r) for r in input_roles))
    a = ["{env.python}", "-B", "{entry_script}"]
    for r in roles:
        a.extend([f"--{r.replace('_', '-')}", f"{{in.{r}?}}"])
    for pn in dict.fromkeys(str(k) for k in param_names):
        a.extend([f"--{pn.replace('_', '-')}", f"{{param.{pn}}}"])
    a.extend(["--out", "{out.dir}"])
    return MethodSpec(
        method_id=p.name,
        capability_version=f"{stem}@local",
        description=f"Local Python script {p.name}",
        argv_template=tuple(a),
        entry_script=p,
        input_roles=tuple(roles),
        optional_roles=frozenset(roles),
        expected_outputs=(),
        code_closure=canonical_sha256({"schema": "gx.v3.script/1", "sha256": sha}),
        source_mode="script",
        package_id=stem,
        package_version="local",
        package_sha=sha,
    )


def load_installed_method_spec(catalog: Catalog, key: Key, capability_version: str) -> MethodSpec:
    """Load any installed GX plugin capability with full site placeholder expansion (0/224 leftover tokens)."""
    pm = load_package_method(catalog, key, capability_version)
    man = pm.manifest
    entry = man.get("entry") if isinstance(man.get("entry"), Mapping) else {}
    argv = tuple(str(x) for x in (entry.get("argv_template") or ()))
    launch_env = {str(k): str(v) for k, v in (entry.get("launch_env") or {}).items()}
    roles: list[str] = []
    req_roles: set[str] = set()
    opt_roles: set[str] = set()
    for tok in argv:
        for m in _IN_PH_RE.finditer(tok):
            r, opt_q = m.group(1), m.group(3)
            if r not in roles:
                roles.append(r)
            (opt_roles if opt_q == "?" else req_roles).add(r)
    outs = tuple(str(o["name"]) for o in (man.get("outputs") or ()) if isinstance(o, Mapping) and o.get("name"))
    mc = (man.get("applicable_domain") or {}).get("gx.method_contract/1") or {}
    out_meta = mc.get("output_slots") if isinstance(mc, Mapping) else {}
    otypes = {
        str(k): str(v["object_type"])
        for k, v in (out_meta or {}).items()
        if isinstance(v, Mapping) and v.get("object_type")
    }
    env_py, ph_vals = resolve_manifest_placeholders(man)
    mcard = man.get("method_card") if isinstance(man.get("method_card"), Mapping) else {}
    return MethodSpec(
        method_id=capability_version,
        capability_version=capability_version,
        description=str(mcard.get("objective") or pm.package.manifest.description or ""),
        argv_template=argv,
        entry_script=pm.entry_script_path,
        env_python=env_py,
        placeholder_values=ph_vals,
        launch_env=launch_env,
        input_roles=tuple(roles),
        optional_roles=frozenset(opt_roles - req_roles),
        expected_outputs=outs,
        output_types=otypes,
        parameter_defaults=dict(man.get("parameter_defaults") or {}),
        resources=dict(man.get("resources") or _DEFAULT_RESOURCES),
        verifier=dict(pm.verifier) if pm.verifier else None,
        code_closure=canonical_sha256({"schema": "gx.v3.installed/1", "pkg": pm.package.pin.digest, "cap": capability_version}),
        source_mode="installed",
        package_id=pm.package.pin.id,
        package_version=pm.package.pin.version,
        package_sha=pm.package.pin.digest,
    )


class UnifiedCatalog:
    """Single source of truth for discovery (`search`) and execution (`resolve`): every found method is runnable."""

    def __init__(self, *, load_installed: bool = True, work_dir: Path | None = None) -> None:
        self._work_dir = Path(work_dir).resolve() if work_dir else None
        self._methods: dict[str, MethodSpec] = {}
        self._callables: dict[str, tuple[Callable[..., Any], dict[str, Any]]] = {}
        self._objects: dict[str, dict[str, Any]] = {}
        self._installed_loaded = False
        self._load_installed = load_installed

    def _ensure_installed(self) -> None:
        if self._installed_loaded or not self._load_installed:
            return
        self._installed_loaded = True
        try:
            cat = Catalog.current()
        except Exception:
            return
        for key in sorted(cat.keys()):
            try:
                pkg = cat.verified(key)
            except Exception:
                continue
            if not any(e.contract == "capability" for e in pkg.manifest.extensions):
                continue
            for rel, data in sorted(pkg.files.items()):
                if not rel.endswith(".json") or rel == "gx_plugin.json":
                    continue
                try:
                    doc = strict_json_loads(data, require_object=True)
                except Exception:
                    continue
                man = doc.get("manifest")
                if not isinstance(man, Mapping) or "capability_id" not in man or "version" not in man:
                    continue
                cap_ver = f"{man['capability_id']}@{man['version']}"
                if cap_ver not in self._methods:
                    try:
                        self._methods[cap_ver] = load_installed_method_spec(cat, key, cap_ver)
                    except Exception:
                        continue

    def add_tool(self, name: str, fn: Callable[..., Any], *, description: str = "", kind: str = "tool") -> dict[str, Any]:
        meta = {"id": name, "kind": kind, "description": description or (fn.__doc__ or "").strip().splitlines()[0] if (description or fn.__doc__) else ""}
        self._callables[name] = (fn, meta)
        return meta

    def add_mcp(self, name: str, *, server: str, tool_name: str, handler: Callable[..., Any], description: str = "") -> dict[str, Any]:
        meta = {"id": name, "kind": "mcp", "server": server, "tool_name": tool_name, "description": description}
        self._callables[name] = (handler, meta)
        return meta

    def register_method(self, spec: MethodSpec) -> dict[str, Any]:
        self._methods[spec.method_id] = spec
        return spec.to_summary()

    def get_callable(self, name: str) -> Callable[..., Any] | None:
        item = self._callables.get(name)
        return item[0] if item else None

    def resolve_method(
        self,
        name: str,
        *,
        work_dir: Path | None = None,
        input_roles: Sequence[str] = (),
        param_names: Sequence[str] = (),
    ) -> MethodSpec | None:
        # 1. Explicit registered method
        if name in self._methods:
            return self._methods[name]
        # 2. Direct script path (absolute or relative to work_dir) -> instant Codex-native script execution!
        wdir = work_dir or self._work_dir
        cand = Path(name)
        if not cand.is_absolute() and wdir is not None:
            cand = (wdir / name)
        if cand.suffix == ".py" and cand.is_file():
            return load_python_script_spec(cand, input_roles=input_roles, param_names=param_names)
        if wdir is not None and not name.endswith(".py"):
            cand_py = wdir / f"{name}.py"
            if cand_py.is_file():
                return load_python_script_spec(cand_py, input_roles=input_roles, param_names=param_names)
        # 3. Installed GX capability (exact or latest version by capability_id prefix)
        self._ensure_installed()
        if name in self._methods:
            return self._methods[name]
        # Match bare capability_id without @version (pick highest version!)
        matches = [m for mid, m in self._methods.items() if mid.split("@", 1)[0] == name]
        if matches:
            matches.sort(key=lambda m: m.capability_version)
            return matches[-1]
        return None

    def search(self, *, query: str | None = None, kind: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        self._ensure_installed()
        items: list[dict[str, Any]] = []
        if kind in (None, "tool", "mcp", "method"):
            for name, (_fn, meta) in sorted(self._callables.items()):
                items.append(dict(meta))
        if kind in (None, "method", "script") and self._work_dir and self._work_dir.is_dir():
            for pyf in sorted(self._work_dir.glob("*.py")):
                items.append({"id": pyf.name, "kind": "script", "path": str(pyf), "description": f"Local script {pyf.name}"})
        if kind in (None, "method"):
            for mid in sorted(self._methods):
                items.append({"kind": "method", **self._methods[mid].to_summary()})
        if query:
            q = query.strip().lower()
            tokens = [t for t in re.split(r"[\s/_.-]+", q) if t]
            scored: list[tuple[int, str, dict[str, Any]]] = []
            for it in items:
                iid = str(it.get("id") or "").lower()
                blob = f"{iid} {str(it.get('description') or '').lower()}"
                score = 0
                if iid == q:
                    score += 100
                elif q in iid:
                    score += 40
                for tok in tokens:
                    if tok in iid:
                        score += 15
                    elif tok in blob:
                        score += 5
                if score > 0:
                    scored.append((-score, iid, it))
            scored.sort(key=lambda x: (x[0], x[1]))
            items = [x[2] for x in scored]
        return items[:limit]
