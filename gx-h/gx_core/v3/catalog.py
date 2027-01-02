"""Unified zero-ceremony Method Catalog for GX v3 (zero p0, zero bio imports).

One seamless path from discovery (`search`) to execution (`to_bound_call`):
  - Any brain-written `.py` script in `work/` runs directly (with or without `GX_METHOD_SPEC`).
  - Single-file scientific methods in `gx_libs/methods/`, skills in `gx_libs/skills/`, and databases in `gx_libs/databases/`.
  - Any Python callable (`add_tool`) or MCP handler (`add_mcp`) registers in 1 line.
"""
from __future__ import annotations

import ast, hashlib, json, math, os, re, sys, uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gx_libs.services.station_discovery import (
    build_ambient_station_snapshot as _build_ambient_station_snapshot_impl,
    direct_libraries as _direct_libraries,
    discover_databases,
    discover_optional_skills,
    discover_pack_method_files,
    discover_station_method_files,
    domain_library_paths,
    domain_media_types,
    domain_uri_shorthands,
    harness_root,
    is_trusted_method_path,
    load_domain_manifests as _load_domain_manifests,
    load_site_environments as _load_site_environments_impl,
    read_database,
    read_optional_skill,
    resolve_default_science_python,
    schema_compatibility as _schema_compatibility,
)

from ..capabilities import pkg_digest
from ..errors import ArtifactHashMismatch, SchemaInvalid
from ..plugins.catalog import Catalog
from ..v2.artifacts import ArtifactStore, NamedInputEdge
from ..v2.budgets import BudgetLedger
from ..v2.compute import BoundCall
from ..v2.ops_policy import compute_science_key, resolve_policy
from ..v2.store import Store, canonical_sha256, strict_json_loads
from ..v2.verifier import LoadedVerifier, VerifierContribution, VerifierRegistry

_IN_PH_RE = re.compile(r"\{in\.([A-Za-z0-9_-]+)(?:\.(\d+))?(\?)?\}")
_PARAM_PH_RE = re.compile(r"\{param\.([A-Za-z0-9_-]+)\}")
_DEFAULT_RESOURCES: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256}
_DEFAULT_SCRIPT_RESOURCES: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": 300, "memory_mib": None}
bio_library_paths = domain_library_paths


def load_site_environments(hroot: Path | None = None) -> dict[str, dict[str, Any]]:
    return _load_site_environments_impl(hroot)
WS_MAX_FILE_BYTES = 256 * 1024 * 1024
WS_MAX_TOTAL_BYTES = 512 * 1024 * 1024
WS_MAX_ENTRIES = 1024
_WS_LAUNCHER_SRC = """import hashlib, json, os, shutil, sys
from pathlib import Path

map_p = Path(sys.argv[1]).resolve()
sep = sys.argv.index("--", 2)
user_args = sys.argv[sep + 1:]
doc = json.loads(map_p.read_text(encoding="utf-8"))
in_root = map_p.parent.parent
work = Path.cwd().resolve()
out_dir = Path(os.environ["GX_OUT_DIR"]).resolve()
out_dir.mkdir(parents=True, exist_ok=True)
by_slot = {}
for child in in_root.iterdir():
    if child.is_dir() and "_" in child.name:
        pref = child.name.split("_", 1)[0]
        if pref.isdigit():
            files = [p for p in child.iterdir() if p.is_file()]
            if files:
                by_slot[int(pref)] = files[0]
for ent in doc.get("files") or ():
    rel = str(ent["path"]).replace("\\\\", "/").lstrip("/")
    if not rel or rel == "out" or rel.startswith("out/") or ".." in Path(rel).parts:
        raise SystemExit(f"unsafe workspace snapshot path: {rel!r}")
    src = by_slot.get(int(ent["edge_index"]))
    if src is None or not src.is_file():
        raise SystemExit(f"missing staged file for {rel!r} (slot {ent['edge_index']})")
    if hashlib.sha256(src.read_bytes()).hexdigest() != str(ent["sha256"]):
        raise SystemExit(f"sha256 mismatch for staged file {rel!r}")
    dst = (work / rel).resolve()
    if not dst.is_relative_to(work):
        raise SystemExit(f"path escapes job work dir: {rel!r}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
out_link = work / "out"
if out_link.exists() or out_link.is_symlink():
    raise SystemExit("conflicting 'out' path in isolated job work dir")
os.symlink(str(out_dir), str(out_link))
if os.path.realpath(out_link) != os.path.realpath(out_dir):
    raise SystemExit("work/out alias target mismatch")
entry_p = (work / str(doc["entry"])).resolve()
if not entry_p.is_file() or not entry_p.is_relative_to(work):
    raise SystemExit(f"missing restored entry script: {doc.get('entry')!r}")
env = dict(os.environ)
orig_wd = str(env.get("GX_WORK_DIR") or "")
env["GX_WORK_DIR"] = str(work)
pp = [str(work)] + [x for x in env.get("PYTHONPATH", "").split(os.pathsep) if x and x != orig_wd]
env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(pp))
os.execvpe(sys.executable, [sys.executable, "-B", str(entry_p), *user_args], env)
"""
_WS_LAUNCHER_SHA = hashlib.sha256(_WS_LAUNCHER_SRC.encode("utf-8")).hexdigest()


def _seal_or_reuse_internal(store: Store, artifacts: ArtifactStore, run_id: str, data: bytes, *, media_type: str, object_type: str, origin_ref: str) -> Any:
    """Idempotently seal internal launcher/script/workspace artifacts so identical op_id replays keep exact refs."""
    sha = hashlib.sha256(data).hexdigest()
    row = store.conn.execute("SELECT ref FROM artifacts WHERE run_id=? AND object_type=? AND origin_ref=? AND sha256=? LIMIT 1", (run_id, object_type, origin_ref, sha)).fetchone()
    if row is not None:
        try:
            return artifacts.verify(str(row["ref"]), run_id=run_id)
        except Exception:
            pass
    return artifacts.seal(run_id, data, media_type=media_type, object_type=object_type, origin_ref=origin_ref)


def validate_dataset_manifest(raw: bytes | Mapping[str, Any]) -> dict[str, Any]:
    """Validate a `gx.dataset_manifest/1` reference for large/directory datasets (TB Cryo-EM, Zarr, MD, FITS)."""
    doc = dict(raw) if isinstance(raw, Mapping) else strict_json_loads(raw, require_object=True)
    if doc.get("schema") != "gx.dataset_manifest/1":
        raise SchemaInvalid(f"expected schema 'gx.dataset_manifest/1', got {doc.get('schema')!r}")
    root_uri = str(doc.get("root_uri") or "").strip()
    if not root_uri:
        raise SchemaInvalid("gx.dataset_manifest/1 requires non-empty root_uri")
    ver = str(doc.get("version") or "").strip()
    croot = str(doc.get("content_root") or "").strip()
    vmode = str(doc.get("verification") or "exploratory").strip().lower()
    local_verified = True
    if root_uri.startswith("file://"):
        lpath = Path(root_uri[7:]).resolve()
        if not lpath.exists():
            raise SchemaInvalid(f"dataset manifest local root_uri does not exist: {root_uri!r}")
        if lpath.is_file() and re.fullmatch(r"sha256:[0-9a-f]{64}", croot):
            local_verified = hashlib.sha256(lpath.read_bytes()).hexdigest() == croot.split(":", 1)[1]
        else:
            local_verified = False
    return {
        "schema": "gx.dataset_manifest/1", "root_uri": root_uri, "version": ver, "content_root": croot,
        "files": doc.get("files"), "bytes": doc.get("bytes"), "verification": vmode,
        "trusted_reusable": bool(local_verified and vmode == "immutable_version" and ver.lower() not in ("", "latest", "head", "current") and re.fullmatch(r"sha256:[0-9a-f]{64}", croot)),
    }


def _with_gx_out_dir(argv: Sequence[str]) -> tuple[str, ...]:
    """Ensure every script sees GX_OUT_DIR={out.dir} in its environment without touching Stage 0 compute.py."""
    toks = [str(x) for x in argv]
    if not toks:
        raise SchemaInvalid("script argv_template cannot be empty")
    if len(toks) >= 2 and toks[0] == "/usr/bin/env" and toks[1].startswith("GX_OUT_DIR="):
        toks[1] = "GX_OUT_DIR={out.dir}"
        return tuple(toks)
    return ("/usr/bin/env", "GX_OUT_DIR={out.dir}", *toks)


def v3_limits_provider() -> dict[str, Any]:
    from .. import config as _gx_config
    base = dict(_gx_config.limits())
    switches = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in (base.get("switches") or {}).items()}
    if isinstance(gpu_sw := switches.get("gpu_jobs"), Mapping) and gpu_sw.get("value") is True:
        switches["gpu_jobs"] = {**gpu_sw, "scope": None}
    base["switches"] = switches
    if isinstance(gpu_lim := base.get("gpu"), Mapping):
        gl = dict(gpu_lim)
        raw_mib = (os.environ.get("GX_GPU_MAX_MIB") or "").strip()
        if raw_mib.isdigit() and int(raw_mib) > 0:
            gl["max_self_memory_mib"] = int(raw_mib)
        raw_wmin = (os.environ.get("GX_GPU_MAX_WALL_MINUTES") or "").strip()
        if raw_wmin.isdigit() and int(raw_wmin) > 0:
            gl["max_wall_minutes"] = int(raw_wmin)
        base["gpu"] = gl
    return base


def parse_seeds(raw: Any) -> list[int]:
    """Parse int, list of ints, or comma-separated seed string (e.g. '101,202') into list[int]."""
    if raw is None:
        return []
    if isinstance(raw, int) and not isinstance(raw, bool):
        return [int(raw)]
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
        if not parts:
            return []
        return [int(p) for p in parts]
    if isinstance(raw, Sequence):
        out: list[int] = []
        for item in raw:
            out.extend(parse_seeds(item))
        return out
    raise SchemaInvalid(f"invalid seeds specification: {raw!r}")


def _version_sort_key(cap_ver: str) -> tuple[Any, ...]:
    ver = cap_ver.split("@", 1)[1] if "@" in cap_ver else ""
    parts = re.split(r"([0-9]+)", ver)
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts if p)


class _CompatVerifierContext:
    """Read-only adapter bridging Stage 0 ReadOnlyVerifierContext to plugin verifier contracts (STAGE0_DIFF=0)."""

    __slots__ = ("_inner", "_hroot")

    def __init__(self, inner: Any, hroot: Path) -> None:
        self._inner = inner
        self._hroot = hroot

    def describe(self, ref: str) -> dict[str, Any]:
        info = dict(self._inner.describe(ref))
        if str(info.get("media_type") or "") == "application/octet-stream" and not info.get("rel_path"):
            try:
                head = self._inner.read_bytes(ref)[:64].lstrip()
                for rule in _load_domain_manifests(self._hroot)["sniff_rules"]:
                    if rule.get("verifier_rel_path") and any(head.startswith(str(p).encode("utf-8")) for p in rule["prefixes"]):
                        info["media_type"] = str(rule.get("media_type") or info["media_type"])
                        info["rel_path"] = str(rule["verifier_rel_path"])
                        break
            except Exception:
                pass
        return info

    def read_bytes(self, ref: str, *, expected_sha256: str | None = None) -> bytes:
        raw = self._inner.read_bytes(ref)
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != str(expected_sha256):
            raise ArtifactHashMismatch(f"artifact {ref} sha256 mismatch against expected_sha256")
        return raw

    def read_json(self, ref: str) -> Any:
        return self._inner.read_json(ref)

    def contract_schema(self, name: str = "science_io") -> dict[str, str]:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+", name):
            raise SchemaInvalid(f"invalid contract schema name: {name!r}")
        cdir = (self._hroot / "contracts").resolve()
        path = (cdir / f"{name}.schema.json").resolve()
        if path.parent != cdir or not path.is_file():
            raise SchemaInvalid(f"unknown contract schema: {name!r}")
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def pkg_digest_helper(self) -> dict[str, str]:
        path = Path(pkg_digest.__file__).resolve()
        return {
            "digest_spec": pkg_digest.DIGEST_SPEC,
            "module_path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


class V3VerifierRegistry(VerifierRegistry):
    """VerifierRegistry subclass adapting Stage 0 ReadOnlyVerifierContext for all 31 bio-verifiers (STAGE0_DIFF=0)."""

    def __init__(self, catalog: Catalog | None = None, *, hroot: Path | None = None) -> None:
        super().__init__(catalog=catalog)
        self._hroot = (hroot or harness_root()).resolve()
        self._wrapped_cache: dict[tuple[str, str | None], LoadedVerifier] = {}

    def load(self, verifier_id: str, *, expected_digest: str | None = None) -> LoadedVerifier:
        ckey = (verifier_id, expected_digest)
        if ckey in self._wrapped_cache:
            return self._wrapped_cache[ckey]
        base = super().load(verifier_id, expected_digest=expected_digest)
        orig_eval = base.contribution.evaluate
        hroot = self._hroot

        def _adapted_evaluate(*, run_id: str, job_id: str, capability: str, staged_files: Any, admission: Any, ctx: Any, **kwargs: Any) -> Any:
            norm_adm = dict(admission) if isinstance(admission, Mapping) else admission
            if isinstance(norm_adm, dict) and isinstance(norm_adm.get("inputs"), list):
                norm_adm["inputs"] = [{**dict(inp), "artifact_ref": inp.get("artifact_ref") or inp.get("ref")} if isinstance(inp, Mapping) else inp for inp in norm_adm["inputs"]]
            compat_ctx = _CompatVerifierContext(ctx, hroot) if ctx is not None else None
            try:
                return orig_eval(run_id=run_id, job_id=job_id, capability=capability, staged_files=staged_files, admission=norm_adm, ctx=compat_ctx, host_python=sys.executable, **kwargs)
            except TypeError:
                return orig_eval(run_id=run_id, job_id=job_id, capability=capability, staged_files=staged_files, admission=norm_adm, ctx=compat_ctx)

        wrapped = LoadedVerifier(base.verifier_id, base.package_id, base.package_version, base.package_sha, VerifierContribution(base.contribution.verifier_id, base.contribution.operator_version, _adapted_evaluate))
        self._wrapped_cache[ckey] = wrapped
        return wrapped


def validate_or_infer_upstream_output_name(store: Store, artifacts: ArtifactStore, run_id: str, art: Any, *, out_name: str | None = None, src_ref: str | None = None, role: str = "input") -> str | None:
    """Resolve & validate upstream output name across direct jobs, reused artifacts, AND continued linked artifacts."""
    actual_out_name: str | None = None
    eff_run, eff_art, eff_src = run_id, art, src_ref
    for _ in range(16):
        if not eff_src and eff_art.origin_ref and eff_art.origin_ref.startswith("continued:") and len(parts := eff_art.origin_ref.split(":", 2)) == 3:
            try:
                eff_run, eff_art = parts[1], artifacts.describe(parts[2], run_id=parts[1])
                if eff_art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (eff_art.origin_ref, eff_run)).fetchone():
                    eff_src = eff_art.origin_ref
                continue
            except Exception:
                break
        break
    if not eff_src and eff_art.origin_ref and eff_art.origin_ref.startswith("reused:"):
        if rev_row := store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='job.reused' AND subject_id=? LIMIT 1", (eff_run, eff_art.ref)).fetchone():
            rpay = strict_json_loads(rev_row["payload_json"], require_object=True)
            actual_out_name = str(rpay["output_name"]) if rpay.get("output_name") else None
            if out_name and actual_out_name and actual_out_name != str(out_name):
                raise SchemaInvalid(f"input role {role!r} bound ref {art.ref} does not match reused output {out_name!r} (actual {actual_out_name!r})")
    elif eff_src:
        if (jrow := store.conn.execute("SELECT completion_ref FROM jobs WHERE job_id=? AND run_id=?", (eff_src, eff_run)).fetchone()) and jrow["completion_ref"]:
            omap = (artifacts.read_json(str(jrow["completion_ref"]), run_id=eff_run) or {}).get("outputs")
            if isinstance(omap, Mapping):
                if out_name:
                    ent = omap.get(str(out_name))
                    if not isinstance(ent, Mapping) or ent.get("artifact_ref") != eff_art.ref:
                        raise SchemaInvalid(f"input role {role!r} bound ref {art.ref} does not match upstream {eff_src}:{out_name}")
                else:
                    actual_out_name = next((str(k) for k, ent in omap.items() if isinstance(ent, Mapping) and ent.get("artifact_ref") == eff_art.ref), None)
    elif not out_name:
        if (ev_a := store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind IN ('source.acquired','source.materialized') AND subject_id=? ORDER BY event_id DESC LIMIT 1", (eff_run, eff_art.ref)).fetchone()) and ev_a["payload_json"]:
            ap = strict_json_loads(ev_a["payload_json"], require_object=True)
            if cand_nm := (ap.get("rel_path") or ap.get("orig_name")):
                actual_out_name = Path(str(cand_nm)).name
        elif eff_art.origin_ref and eff_art.origin_ref.startswith("path:") and len(parts_p := eff_art.origin_ref.split(":", 2)) == 3 and parts_p[2]:
            actual_out_name = Path(parts_p[2]).name
    return out_name or actual_out_name


@dataclass(frozen=True)
class MethodSpec:
    """Minimal, uniform execution descriptor for installed tools, single-file scripts, and registered methods."""

    method_id: str
    capability_version: str
    description: str
    argv_template: tuple[str, ...]
    entry_script: Path | None = None
    env_python: str | None = None
    launch_env: Mapping[str, str] = field(default_factory=dict)
    input_roles: tuple[str, ...] = ()
    optional_roles: frozenset[str] = frozenset()
    expected_outputs: tuple[str, ...] = ()
    declared_outputs: tuple[str, ...] = ()
    output_types: Mapping[str, str] = field(default_factory=dict)
    parameter_defaults: Mapping[str, Any] = field(default_factory=dict)
    resources: Mapping[str, Any] = field(default_factory=lambda: dict(_DEFAULT_RESOURCES))
    gpu_resources: Mapping[str, Any] = field(default_factory=dict)
    verifier: Mapping[str, str] | None = None
    code_closure: str = "inline"
    source_mode: str = "script"  # "script" | "installed" | "registered"
    package_id: str | None = None
    package_version: str | None = None
    package_sha: str | None = None
    limitations: str = ""
    method_card: Mapping[str, Any] = field(default_factory=dict)
    input_slots: Mapping[str, Any] = field(default_factory=dict)
    env_id: str | None = None
    reusable: bool = False
    tier: str = ""
    origin: str = "builtin"
    local_deps: Mapping[str, str] = field(default_factory=dict)
    ext_deps: Mapping[str, str] = field(default_factory=dict)
    local_dep_bytes: Mapping[str, bytes] = field(default_factory=dict, repr=False)
    entry_bytes: bytes | None = field(default=None, repr=False)

    def to_summary(self) -> dict[str, Any]:
        req_params = sorted({pm for tok in self.argv_template for pm in _PARAM_PH_RE.findall(tok) if pm not in self.parameter_defaults})
        ver = (self.method_card or {}).get("verified")
        return {
            "id": self.method_id, "capability_version": self.capability_version, "description": self.description,
            "source_mode": self.source_mode, "inputs": list(self.input_roles), "optional_inputs": sorted(self.optional_roles),
            "outputs": list(self.declared_outputs or self.expected_outputs),
            "required_outputs": list(self.expected_outputs), "required_params": req_params,
            "parameter_defaults": dict(self.parameter_defaults), "gpu_required": self.resources.get("gpu") is not None,
            "gpu_optional": bool(self.gpu_resources), "has_verifier": self.verifier is not None,
            **({"tier": self.tier} if self.tier else {}),
            **({"origin": self.origin} if self.origin and self.origin != "builtin" else {}),
            **({"verified": ver} if ver else {}),
            **({"limitations_hint": (self.limitations[:87] + "...") if len(self.limitations) > 90 else self.limitations} if self.limitations else {}),
        }

    def to_detail(self) -> dict[str, Any]:
        return {
            **self.to_summary(), "limitations": self.limitations, "method_card": dict(self.method_card),
            "input_slots": dict(self.input_slots), "output_types": dict(self.output_types), "resources": dict(self.resources),
            **({"gpu_resources": dict(self.gpu_resources)} if self.gpu_resources else {}),
            **({"source_path": str(self.entry_script)} if self.entry_script is not None else {}),
            "env_id": self.env_id, "env_python": self.env_python,
            "verifier": dict(self.verifier) if self.verifier else None, "argv_template": list(self.argv_template),
        }

    def to_compact_summary(self) -> dict[str, Any]:
        dev = "gpu" if self.resources.get("gpu") else ("gpu_opt" if self.gpu_resources else "cpu")
        ver = (self.method_card or {}).get("verified")
        return {
            "id": self.method_id, "kind": "method", **({"tier": self.tier} if self.tier else {}), "device": dev,
            **({"batch": True} if isinstance((self.method_card or {}).get("batch"), Mapping) else {}),
            **({"verified": ver} if isinstance(ver, str) and len(ver) <= 120 else ({"verified": True} if ver else {})),
            "inputs": list(self.input_roles[:5]),
            "description": (self.description[:110] + "...") if len(self.description) > 113 else self.description,
            **({"limitations_hint": (self.limitations[:87] + "...") if len(self.limitations) > 90 else self.limitations} if self.limitations else {}),
        }

    def to_bound_call(
        self, *, run_id: str, op_id: str, edges: Sequence[NamedInputEdge | Mapping[str, Any]],
        params: Mapping[str, Any] | None, ops: Mapping[str, Any] | None, artifacts: ArtifactStore, store: Store,
        budget_ref: str, effective_seeds: Sequence[int] | None = None, host_verifier: Mapping[str, str] | None = None,
        work_dir: Path | None = None, ws_siblings: Sequence[tuple[str, str, str]] = (),
        enforce_time_limits: bool | None = None,
    ) -> BoundCall:
        role_counts: dict[str, int] = {}
        bound_edges: list[NamedInputEdge] = []
        edge_rel_paths: list[str | None] = []
        skey_inputs: list[dict[str, Any]] = []
        allow_st_env = os.environ.get("GX_HELDOUT_RUN") != "1"
        for raw in edges:
            role, ref, out_name, src_ref, raw_rel = (
                (raw.role, raw.ref, raw.output, raw.source_ref, None) if isinstance(raw, NamedInputEdge)
                else (str(raw["role"]), str(raw["ref"]), raw.get("output"), raw.get("source_ref"), str(raw["rel_path"]).strip() if raw.get("rel_path") else None)
            )
            art = artifacts.verify(ref, run_id=run_id)
            if src_ref is None and art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, run_id)).fetchone():
                src_ref = art.origin_ref
            out_name = validate_or_infer_upstream_output_name(store, artifacts, run_id, art, out_name=out_name, src_ref=src_ref, role=role)
            if not out_name:
                mt, dman = (art.media_type or "").lower(), _load_domain_manifests(allow_station=allow_st_env)
                if mt not in ("", "text/plain", "application/octet-stream"):
                    out_name = next((f"{role}{ext_d}" for ext_d, mt_d in dman["media_types"].items() if mt_d and mt_d.lower() == mt), None)
                out_name = out_name or (f"{role}.csv" if "csv" in mt else f"{role}.tsv" if ("tab-separated" in mt or "tsv" in mt) else f"{role}.json" if "json" in mt else None)
                if not out_name:
                    try:
                        with (artifacts.blobs_dir / art.sha256[:2] / art.sha256).open("rb") as fh:
                            head = fh.read(64).lstrip()
                        out_name = next((f"{role}.{r['ext']}" for r in dman["sniff_rules"] if any(head.startswith(str(pr).encode("utf-8")) for pr in r["prefixes"])), f"{role}.json" if head.startswith((b"{", b"[")) else None)
                    except Exception:
                        pass
            seq = role_counts.get(role, 0)
            role_counts[role] = seq + 1
            bound_edges.append(NamedInputEdge(role=role, ref=art.ref, output=out_name, seq=seq, origin="explicit", source_ref=src_ref))
            edge_rel_paths.append(raw_rel)
            skey_inputs.append({"role": role, "seq": seq, "output": out_name, "sha256": art.sha256})

        def _clean_in_tok(tok: str) -> tuple[bool, str]:
            for m in _IN_PH_RE.finditer(tok):
                r, seq_s, opt_q = m.group(1), m.group(2), m.group(3)
                cnt = role_counts.get(r, 0)
                if (seq_s is not None and int(seq_s) >= cnt) or cnt == 0:
                    if opt_q == "?" and cnt == 0:
                        return True, tok
                    raise SchemaInvalid(f"{self.capability_version}: missing required input {r!r}")
            return False, _IN_PH_RE.sub(lambda m: f"{{in.{m.group(1)}.{m.group(2)}}}" if m.group(2) is not None else f"{{in.{m.group(1)}}}", tok)

        eff_argv, raw_argv, i = [], list(self.argv_template), 0
        while i < len(raw_argv):
            tok, nxt = raw_argv[i], (raw_argv[i + 1] if i + 1 < len(raw_argv) else None)
            if nxt is not None and tok.startswith("--") and _IN_PH_RE.fullmatch(nxt):
                drop, norm_nxt = _clean_in_tok(nxt)
                if not drop:
                    eff_argv.extend([tok, norm_nxt])
                i += 2
                continue
            drop, norm_tok = _clean_in_tok(tok)
            if not drop:
                eff_argv.append(norm_tok)
            i += 1
        cmd_idx = 0
        if eff_argv and eff_argv[0] == "/usr/bin/env":
            cmd_idx = 1
            while cmd_idx < len(eff_argv) and "=" in eff_argv[cmd_idx] and not eff_argv[cmd_idx].startswith("-"):
                cmd_idx += 1
        if cmd_idx >= len(eff_argv):
            raise SchemaInvalid(f"{self.capability_version}: empty command remaining in argv_template after expansion")

        if params and self.package_version != "local":
            bound_p = {pm for tok in eff_argv for pm in _PARAM_PH_RE.findall(tok)}
            allowed_p = bound_p | ({"device"} if self.gpu_resources else set())
            if unknown_p := sorted(set(params) - allowed_p):
                raise SchemaInvalid(
                    f"{self.capability_version}: unknown/unconsumed parameter(s) {unknown_p}; valid parameters: {sorted(allowed_p)}"
                )
        eff_params = {**self.parameter_defaults, **(params or {})}
        if effective_seeds:
            seed_list = [int(s) for s in effective_seeds]
            bound_params = {pm for tok in eff_argv for pm in _PARAM_PH_RE.findall(tok)}
            has_multi = any(k in bound_params for k in ("seeds", "model_seeds"))
            for k_one in ("seed", "random_seed"):
                if k_one in bound_params:
                    eff_params[k_one] = seed_list[0]
            for k_many in ("seeds", "model_seeds"):
                if k_many in bound_params:
                    eff_params[k_many] = list(seed_list) if isinstance(self.parameter_defaults.get(k_many), list) else ",".join(str(s) for s in seed_list)
            if "num_seeds" in bound_params:
                eff_params["num_seeds"] = len(seed_list)
            patched_req = False
            for idx_e, be in enumerate(list(bound_edges)):
                for sp in _load_domain_manifests()["request_seed_patches"]:
                    if be.role != sp["role"]:
                        continue
                    try:
                        req_doc = artifacts.read_json(be.ref, run_id=run_id)
                    except Exception:
                        req_doc = None
                    fld, cpref = sp["field"], sp.get("capability_prefix", "")
                    is_trusted_cap = (self.package_version != "local") and (self.entry_script is None or is_trusted_method_path(self.entry_script))
                    if is_trusted_cap and isinstance(req_doc, dict) and (self.capability_version.startswith(cpref) if cpref else (fld in req_doc)):
                        patched_req = True
                        if req_doc.get(fld) != seed_list:
                            p_art = artifacts.seal(run_id, json.dumps({**req_doc, fld: list(seed_list)}, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"), media_type="application/json", object_type=sp.get("object_type", "gx.request/1"), origin_ref=f"seed_patch:{be.ref}")
                            with store.tx():
                                store.append(run_id, "source.derived", "engine", {"origin_run": run_id, "ref": p_art.ref, "parent_edges": [{"origin_run": run_id, "role": be.role, "ref": be.ref}]}, subject_id=p_art.ref)
                            out_nm = be.output or f"{be.role}.json"
                            bound_edges[idx_e] = NamedInputEdge(role=be.role, ref=p_art.ref, output=out_nm, seq=be.seq, origin=be.origin, source_ref=be.source_ref)
                            skey_inputs[idx_e] = {"role": be.role, "seq": be.seq, "output": out_nm, "sha256": p_art.sha256}
            bound_seed_p = any(k in bound_params for k in ("seed", "random_seed", "seeds", "model_seeds"))
            if not (bound_seed_p or patched_req):
                raise SchemaInvalid(f"{self.capability_version} cannot enforce effective_seeds={seed_list}: no bound seed parameter or applicable request patch")
            if len(seed_list) > 1 and not (has_multi or patched_req) and any(k in bound_params for k in ("seed", "random_seed")):
                raise SchemaInvalid(f"{self.capability_version} only supports a single scalar seed; pass 1 seed per call (got {seed_list})")

        # 4. Snapshot exact hashed script & workspace view into immutable ArtifactStore storage (zero TOCTOU drift!)
        eff_entry: str | None = str(self.entry_script) if self.entry_script is not None else None
        eff_launch_env = dict(self.launch_env)
        eff_closure = self.code_closure

        def _read_dep_bytes(rel_p: str, exp_sha: str) -> bytes:
            d_raw = self.local_dep_bytes.get(rel_p)
            if d_raw is None:
                assert self.entry_script is not None
                src_d = (self.entry_script.parent / rel_p).resolve()
                if not src_d.is_file():
                    raise SchemaInvalid(f"local script dependency {rel_p!r} disappeared before snapshot")
                d_raw = src_d.read_bytes()
            if hashlib.sha256(d_raw).hexdigest() != exp_sha:
                raise SchemaInvalid(f"local script dependency {rel_p!r} changed after hash calculation; re-submit")
            return d_raw

        is_ws_script = (
            self.source_mode == "script"
            and self.entry_script is not None
            and work_dir is not None
            and self.entry_script.resolve().is_relative_to(Path(work_dir).resolve())
            and (self.entry_bytes is not None or self.entry_script.is_file())
        )
        if is_ws_script and self.entry_script is not None:
            sbytes = self.entry_bytes if self.entry_bytes is not None else self.entry_script.read_bytes()
            sart = _seal_or_reuse_internal(store, artifacts, run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            ws_files, used_paths = [], {self.entry_script.name, "out"}
            explicit_bnames = [Path(e.output or f"{e.role}.bin").name for e in bound_edges]
            bname_counts = {bn: explicit_bnames.count(bn) for bn in set(explicit_bnames)}
            for idx_e, edge in enumerate(bound_edges):
                art_e = artifacts.describe(edge.ref, run_id=run_id)
                if art_e.object_type == "gx.dataset_manifest/1":
                    validate_dataset_manifest(artifacts.read_bytes(edge.ref, run_id=run_id))
                bn = explicit_bnames[idx_e]
                if bname_counts.get(bn) == 1 and bn not in used_paths and "/" not in bn and bn not in (".", ".."):
                    used_paths.add(bn)
                    ws_files.append({"path": bn, "edge_index": idx_e, "sha256": art_e.sha256})
                rel_e = edge_rel_paths[idx_e] if idx_e < len(edge_rel_paths) else None
                if not rel_e and art_e.origin_ref and art_e.origin_ref.startswith("path:") and len(parts_o := art_e.origin_ref.split(":", 2)) == 3 and "/" in parts_o[2] and not parts_o[2].startswith("/"):
                    rel_e = parts_o[2]
                if rel_e and "/" in (norm_rel := rel_e.replace("\\", "/").lstrip("/")) and norm_rel not in used_paths and norm_rel != "out" and not norm_rel.startswith("out/") and ".." not in Path(norm_rel).parts:
                    used_paths.add(norm_rel)
                    ws_files.append({"path": norm_rel, "edge_index": idx_e, "sha256": art_e.sha256})
            bound_edges.append(NamedInputEdge("_gx_ws_entry", sart.ref, self.entry_script.name, seq=0, origin="workspace"))
            ws_files.append({"path": self.entry_script.name, "edge_index": len(bound_edges) - 1, "sha256": sart.sha256})
            for dep_seq, (rel_p, exp_sha) in enumerate(sorted(self.local_deps.items())):
                if rel_p in used_paths:
                    continue
                dart = _seal_or_reuse_internal(store, artifacts, run_id, _read_dep_bytes(rel_p, exp_sha), media_type="text/x-python", object_type="gx.script_dep/1", origin_ref=f"dep:{rel_p}")
                bound_edges.append(NamedInputEdge("_gx_ws_dep", dart.ref, Path(rel_p).name, seq=dep_seq, origin="workspace"))
                used_paths.add(rel_p)
                ws_files.append({"path": rel_p, "edge_index": len(bound_edges) - 1, "sha256": exp_sha})
            sib_seq = 0
            for rel_p, sib_ref, sib_sha in ws_siblings:
                if rel_p in used_paths:
                    continue
                bound_edges.append(NamedInputEdge("_gx_ws_in", sib_ref, Path(rel_p).name, seq=sib_seq, origin="workspace"))
                used_paths.add(rel_p)
                ws_files.append({"path": rel_p, "edge_index": len(bound_edges) - 1, "sha256": sib_sha})
                skey_inputs.append({"role": "_gx_ws_in", "seq": sib_seq, "sha256": sib_sha, "path": rel_p})
                sib_seq += 1
            ws_files.sort(key=lambda x: str(x["path"]))
            map_art = _seal_or_reuse_internal(store, artifacts, run_id, json.dumps({"schema": "gx.workspace/1", "entry": self.entry_script.name, "files": ws_files}, sort_keys=True, separators=(",", ":")).encode("utf-8"), media_type="application/json", object_type="gx.workspace/1", origin_ref=f"ws:{self.method_id}")
            bound_edges.append(NamedInputEdge("_gx_ws_map", map_art.ref, "workspace_map.json", seq=0, origin="workspace"))
            launcher_art = _seal_or_reuse_internal(store, artifacts, run_id, _WS_LAUNCHER_SRC.encode("utf-8"), media_type="text/x-python", object_type="gx.script_launcher/1", origin_ref="gx:ws_launcher")
            eff_entry = str(artifacts.blob_path(launcher_art.ref, run_id=run_id))
            if "{entry_script}" in eff_argv:
                e_pos = eff_argv.index("{entry_script}")
                eff_argv = [*eff_argv[: e_pos + 1], "{in._gx_ws_map}", "--", *eff_argv[e_pos + 1 :]]
            eff_closure = canonical_sha256({"closure": self.code_closure, "launcher": _WS_LAUNCHER_SHA, "ws_map": map_art.sha256})
        elif self.source_mode == "script" and self.entry_script is not None and (self.entry_bytes is not None or self.entry_script.is_file()):
            sbytes = self.entry_bytes if self.entry_bytes is not None else self.entry_script.read_bytes()
            sart = artifacts.seal(run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            if self.local_deps:
                bdir = artifacts.root / "script_bundles" / (self.package_sha or self.code_closure)
                bdir.mkdir(parents=True, exist_ok=True)
                def _write_snap(dst: Path, data: bytes) -> None:
                    if not dst.is_file() or hashlib.sha256(dst.read_bytes()).hexdigest() != hashlib.sha256(data).hexdigest():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        tmp = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
                        tmp.write_bytes(data)
                        os.replace(tmp, dst)
                _write_snap(bdir / self.entry_script.name, sbytes)
                for rel_p, exp_sha in sorted(self.local_deps.items()):
                    _write_snap(bdir / rel_p, _read_dep_bytes(rel_p, exp_sha))
                eff_entry = str(bdir / self.entry_script.name)
                cur_pp = [x for x in eff_launch_env.get("PYTHONPATH", "").split(os.pathsep) if x and x != str(self.entry_script.parent)]
                eff_launch_env["PYTHONPATH"] = os.pathsep.join([str(bdir), *cur_pp])
            else:
                eff_entry = str(artifacts.blob_path(sart.ref, run_id=run_id))

        eff_base_resources = dict(self.resources)
        if self.gpu_resources and str(eff_params.get("device") or "").strip().lower() in ("cuda", "gpu"):
            eff_base_resources.update(self.gpu_resources)
        eff_ops = dict(ops) if ops else {}
        eff_env_py, eff_env_id = self.env_python, self.env_id
        if req_eid := str(eff_ops.pop("env_id", "") or "").strip():
            s_envs = load_site_environments()
            if req_eid not in s_envs:
                raise SchemaInvalid(f"unknown ops.env_id: {req_eid!r}")
            eff_env_id, eff_env_py = req_eid, str(s_envs[req_eid].get("python") or "") or eff_env_py
        if eff_env_id:
            ecfg = load_site_environments().get(eff_env_id) or {}
            if isinstance(rt_pref := ecfg.get("argv_prefix"), list) and rt_pref:
                eff_argv = [*eff_argv[:cmd_idx], *rt_pref, *eff_argv[cmd_idx:]]
            for ek, ev in (ecfg.get("env") or {}).items():
                if isinstance(ek, str) and ek.strip() and isinstance(ev, str) and ek not in eff_launch_env:
                    eff_launch_env[ek] = ev
            for ak in ecfg.get("env_allowlist") or ():
                if ak in os.environ and ak not in eff_launch_env:
                    eff_launch_env[ak] = os.environ[ak]
        limits_now = v3_limits_provider()
        raw_timeout = eff_ops.pop("timeout_seconds", None)
        explicit_deadline = (eff_ops.get("wall_seconds") is not None) or (raw_timeout is not None)
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or not (0 < float(raw_timeout) < float("inf")):
                raise SchemaInvalid(f"ops.timeout_seconds must be a positive finite number, got {raw_timeout!r}")
            to_int = max(1, int(math.ceil(float(raw_timeout))))
            if "wall_seconds" in eff_ops and int(eff_ops["wall_seconds"]) != to_int:
                raise SchemaInvalid(f"conflicting ops.wall_seconds={eff_ops['wall_seconds']} and ops.timeout_seconds={raw_timeout}")
            eff_ops["wall_seconds"], explicit_deadline = to_int, True
        raw_cpu_min = eff_base_resources.pop("cpu_min", 4)
        raw_cpu_max = eff_base_resources.pop("cpu_max", 64)
        raw_mem_per_cpu = eff_base_resources.pop("memory_per_cpu_mib", 0)
        req_cpu_threads = eff_ops.pop("cpu_threads", None)
        if req_cpu_threads is not None:
            if isinstance(req_cpu_threads, str) and req_cpu_threads.strip().lower() == "auto":
                eff_base_resources["cpu_threads"] = "auto"
            elif isinstance(req_cpu_threads, bool) or not isinstance(req_cpu_threads, int) or req_cpu_threads <= 0:
                raise SchemaInvalid(f"ops.cpu_threads must be a positive integer or 'auto', got {req_cpu_threads!r}")
            else:
                eff_base_resources["cpu_threads"] = int(req_cpu_threads)
        if isinstance(eff_base_resources.get("cpu_threads"), str) and eff_base_resources["cpu_threads"].strip().lower() == "auto":
            from ..jobs.cpu_cap import effective_cpu_cap
            pool_lim, _ = effective_cpu_cap(limits_now.get("cpu") or {})
            c_min = max(1, min(int(raw_cpu_min or 4), pool_lim))
            c_max = max(c_min, min(int(raw_cpu_max or 64), pool_lim))
            n_cpu = max(c_min, min(c_max, max(1, (pool_lim * 4) // 5)))
            raw_wall_est = eff_ops.get("wall_seconds") if eff_ops.get("wall_seconds") is not None else eff_base_resources.get("wall_seconds", 60)
            if isinstance(raw_wall_est, bool) or not isinstance(raw_wall_est, (int, float)) or raw_wall_est <= 0:
                raise SchemaInvalid(f"wall_seconds must be a positive number, got {raw_wall_est!r}")
            wall_est = int(math.ceil(float(raw_wall_est)))
            try:
                b_cpu = BudgetLedger(store).state(budget_ref)["available"].get("cpu_seconds")
                if isinstance(b_cpu, (int, float)) and not isinstance(b_cpu, bool) and b_cpu > 0:
                    n_cpu = max(1, min(n_cpu, max(1, int(float(b_cpu) // wall_est))))
            except Exception:
                pass
            eff_base_resources["cpu_threads"] = int(n_cpu)
        if raw_mem_per_cpu and isinstance(eff_base_resources.get("cpu_threads"), int):
            scaled_mem = int(eff_base_resources["cpu_threads"]) * int(raw_mem_per_cpu)
            try:
                avail_mib = (int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))) // (1024 * 1024)
                for cgp in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
                    if Path(cgp).is_file():
                        raw_cg = Path(cgp).read_text(encoding="utf-8").strip()
                        if raw_cg.isdigit() and 0 < int(raw_cg) < (1 << 60):
                            avail_mib = min(avail_mib, int(raw_cg) // (1024 * 1024))
                            break
                if avail_mib > 0:
                    scaled_mem = min(scaled_mem, max(256, avail_mib // 3))
            except Exception:
                pass
            base_mem = int(eff_base_resources.get("memory_mib") or 0)
            eff_base_resources["memory_mib"] = max(base_mem, scaled_mem)
        req_gpu_mib, req_gpu_count, req_gpu_scope = eff_ops.pop("gpu_mib", None), eff_ops.pop("gpu_count", None), eff_ops.pop("gpu_scope", None)
        if req_gpu_mib is not None:
            if isinstance(req_gpu_mib, bool) or not isinstance(req_gpu_mib, int) or req_gpu_mib <= 0:
                raise SchemaInvalid(f"ops.gpu_mib must be a positive integer, got {req_gpu_mib!r}")
            eff_base_resources["gpu"] = {"memory_mib": int(req_gpu_mib), "scope": str(req_gpu_scope or "script_gpu")}
        elif req_gpu_count is not None and eff_base_resources.get("gpu") is None:
            eff_base_resources["gpu"] = {"memory_mib": 8192, "scope": str(req_gpu_scope or "script_gpu")}
        g_spec = dict(eff_base_resources["gpu"]) if isinstance(eff_base_resources.get("gpu"), Mapping) else None
        default_g_cnt = g_spec.pop("count", 1) if g_spec is not None else None
        raw_g_cnt = req_gpu_count if req_gpu_count is not None else default_g_cnt
        if raw_g_cnt is not None:
            if isinstance(raw_g_cnt, bool) or not isinstance(raw_g_cnt, int) or raw_g_cnt < 1:
                raise SchemaInvalid(f"gpu.count must be an integer >= 1, got {raw_g_cnt!r}")
            if g_spec is not None and raw_g_cnt > 1:
                g_spec["count"] = int(raw_g_cnt)
        if g_spec is not None:
            eff_base_resources["gpu"] = g_spec
        eff_enforce_time = bool(enforce_time_limits) if enforce_time_limits is not None else explicit_deadline
        ops_cfg = {"schema": "gx.ops/1", "job": [{"match": {"capabilities": [self.capability_version]}, "set": eff_ops}]} if eff_ops else None
        resolved = resolve_policy(
            self.capability_version, base_resources=eff_base_resources, ops_config=ops_cfg,
            limits=limits_now, package_id=self.package_id, package_version=self.package_version,
            package_sha=self.package_sha, enforce_time_limits=eff_enforce_time,
        )
        env_lock_val = eff_env_py
        if eff_env_id:
            ecfg_lock = load_site_environments().get(eff_env_id) or {}
            lock_keys = sorted(set(ecfg_lock.get("env_allowlist") or ()) | set((ecfg_lock.get("env") or {}).keys()))
            lock_pref = list(ecfg_lock.get("argv_prefix") or ())
            if lock_keys or lock_pref:
                env_lock_val = canonical_sha256({
                    "py": eff_env_py,
                    **({"argv_prefix": lock_pref} if lock_pref else {}),
                    **({"env": {ak: eff_launch_env.get(ak) for ak in lock_keys}} if lock_keys else {}),
                })
        skey = compute_science_key(
            self.capability_version, code_closure=eff_closure, inputs=skey_inputs, params=eff_params,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
            env_lock=env_lock_val, numeric_mode=str(eff_params.get("device") or ("gpu" if resolved.gpu else "cpu")),
        )
        eff_verifier = dict(host_verifier) if host_verifier is not None else (dict(self.verifier) if self.source_mode != "script" and self.verifier else None)
        return BoundCall(
            run_id=run_id, op_id=op_id, capability_version=self.capability_version, argv_template=eff_argv,
            inputs=bound_edges, resolved=resolved, science_key=skey, budget_ref=budget_ref, params=eff_params,
            entry_script=eff_entry, expected_outputs=list(self.expected_outputs), output_types=dict(self.output_types),
            launch_env=eff_launch_env, verifier=eff_verifier, effective_seeds=list(effective_seeds) if effective_seeds is not None else None, env_python=eff_env_py,
        )


def _local_script_dep_hashes(script_path: Path, tree: ast.AST | None) -> tuple[dict[str, str], dict[str, bytes]]:
    """Hash & capture local sibling/package `.py` modules imported by a script (up to depth 3) for atomic snapshot & cache identity."""
    if tree is None:
        return {}, {}
    base = script_path.parent.resolve()
    deps: dict[str, str] = {}
    dep_bytes: dict[str, bytes] = {}
    queue: list[tuple[ast.AST, Path, int]] = [(tree, base, 0)]

    def _add_candidate(cand: Path, depth: int) -> None:
        try:
            rc = cand.resolve()
            rel = rc.relative_to(base).as_posix()
        except ValueError:
            return
        if rc == script_path or not rc.is_file() or rel in deps:
            return
        raw_d = rc.read_bytes()
        deps[rel] = hashlib.sha256(raw_d).hexdigest()
        dep_bytes[rel] = raw_d
        try:
            queue.append((ast.parse(raw_d.decode("utf-8"), filename=str(rc)), rc.parent, depth + 1))
        except Exception:
            pass

    def _resolve_dotted(root_dir: Path, dotted: str, extra_names: Sequence[str], depth: int) -> None:
        parts = [p for p in dotted.split(".") if p]
        for i in range(1, len(parts) + 1):
            sub = root_dir.joinpath(*parts[:i])
            _add_candidate(sub.with_suffix(".py"), depth)
            _add_candidate(sub / "__init__.py", depth)
        pkg_dir = root_dir.joinpath(*parts) if parts else root_dir
        for nm in extra_names:
            if nm and nm != "*":
                _add_candidate(pkg_dir / f"{nm}.py", depth)
                _add_candidate(pkg_dir / nm / "__init__.py", depth)

    while queue:
        cur_tree, cur_dir, depth = queue.pop(0)
        if depth >= 3:
            continue
        for node in ast.walk(cur_tree):
            if isinstance(node, ast.Import):
                for al in node.names:
                    _resolve_dotted(base, al.name, (), depth)
            elif isinstance(node, ast.ImportFrom):
                lvl = int(node.level or 0)
                anc = cur_dir
                for _ in range(max(0, lvl - 1)):
                    anc = anc.parent
                if lvl > 0 or node.module:
                    _resolve_dotted(anc if lvl > 0 else base, node.module or "", [al.name for al in node.names], depth)
    return deps, dep_bytes


def load_python_script_spec(
    script_path: Path | str,
    *,
    input_roles: Sequence[str] = (),
    param_names: Sequence[str] = (),
    require_spec: bool = False,
    origin: str = "builtin",
) -> MethodSpec | None:
    """Zero-ceremony loader for ANY `.py` script: uses `GX_METHOD_SPEC` if present, else runs plain Python directly."""
    p = Path(script_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"script not found: {p}")
    raw = p.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    spec_doc: dict[str, Any] | None = None
    tree: ast.AST | None = None
    try:
        tree = ast.parse(raw.decode("utf-8"), filename=str(p))
        for node in tree.body:
            is_spec = (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "GX_METHOD_SPEC" for t in node.targets)) or (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "GX_METHOD_SPEC" and node.value is not None)
            if is_spec:
                val = ast.literal_eval(node.value)
                spec_doc = dict(val) if isinstance(val, Mapping) else None
                break
    except (SyntaxError, ValueError, UnicodeDecodeError):
        spec_doc = None
    if require_spec and spec_doc is None:
        return None
    dep_hashes, dep_bytes = _local_script_dep_hashes(p, tree)
    ext_dep_hashes: dict[str, str] = {}
    if tree is not None:
        lib_roots = [Path(lp).resolve() for lp in domain_library_paths() if Path(lp).is_dir()]
        if lib_roots:
            seen_mods: set[str] = set()
            scan_trees: list[ast.AST] = [tree]
            for rel_d, raw_d in sorted(dep_bytes.items()):
                try:
                    scan_trees.append(ast.parse(raw_d.decode("utf-8"), filename=rel_d))
                except Exception:
                    pass
            while scan_trees:
                cur_t = scan_trees.pop(0)
                imp_mods: set[str] = set()
                for nd in ast.walk(cur_t):
                    if isinstance(nd, ast.Import):
                        imp_mods.update(a.name.split(".", 1)[0] for a in nd.names if a.name)
                    elif isinstance(nd, ast.ImportFrom) and nd.level == 0 and nd.module:
                        imp_mods.add(nd.module.split(".", 1)[0])
                for mname in sorted(imp_mods - seen_mods):
                    seen_mods.add(mname)
                    for lroot in lib_roots:
                        mod_file = lroot / f"{mname}.py"
                        pkg_dir = lroot / mname
                        if mod_file.is_file():
                            try:
                                raw_m = mod_file.read_bytes()
                                ext_dep_hashes[str(mod_file.resolve())] = hashlib.sha256(raw_m).hexdigest()
                                scan_trees.append(ast.parse(raw_m.decode("utf-8"), filename=str(mod_file)))
                            except Exception:
                                pass
                            break
                        if pkg_dir.is_dir() and (pkg_dir / "__init__.py").is_file():
                            for sub_py in sorted(pkg_dir.rglob("*.py")):
                                if "__pycache__" in sub_py.parts:
                                    continue
                                try:
                                    raw_m = sub_py.read_bytes()
                                    ext_dep_hashes[str(sub_py.resolve())] = hashlib.sha256(raw_m).hexdigest()
                                    scan_trees.append(ast.parse(raw_m.decode("utf-8"), filename=str(sub_py)))
                                except Exception:
                                    pass
                            break
    closure_payload: dict[str, Any] = {
        "schema": "gx.v3.script/1",
        "sha256": sha,
        **({"deps": dep_hashes} if dep_hashes else {}),
        **({"ext_deps": ext_dep_hashes} if ext_dep_hashes else {}),
    }
    eff_closure = canonical_sha256(closure_payload)
    eff_pkg_sha = canonical_sha256({"sha256": sha, "deps": dep_hashes, **({"ext_deps": ext_dep_hashes} if ext_dep_hashes else {})}) if (dep_hashes or ext_dep_hashes) else sha

    if spec_doc is not None:
        raw_id = str(spec_doc.get("id") or spec_doc.get("capability_id") or p.stem).strip()
        cap_id, cap_ver = raw_id.split("@", 1) if "@" in raw_id else (raw_id, str(spec_doc.get("version") or "1"))
        cap_ref = f"{cap_id}@{cap_ver}"
        roles, opt_roles, outs, otypes = [], set(), [], {}
        for item in spec_doc.get("inputs") or ():
            if isinstance(item, str):
                roles.append(item)
            elif isinstance(item, Mapping) and (r := str(item.get("role") or item.get("name") or "").strip()):
                roles.append(r)
                if item.get("required") is False or str(item.get("cardinality") or "").startswith("0"):
                    opt_roles.add(r)
        for item in spec_doc.get("outputs") or ():
            if isinstance(item, str):
                outs.append(item)
            elif isinstance(item, Mapping) and item.get("name"):
                outs.append(str(item["name"]))
                if item.get("object_type"):
                    otypes[str(item["name"])] = str(item["object_type"])
        pdefaults = dict(spec_doc.get("parameter_defaults") or {})
        if isinstance(spec_doc.get("argv_template"), list):
            argv = tuple(str(x) for x in spec_doc["argv_template"])
        elif isinstance(spec_doc.get("args"), list):
            argv = ("{env.python}", "-B", "{entry_script}", *(str(x) for x in spec_doc["args"]))
        else:
            argv = ("{env.python}", "-B", "{entry_script}", *(tok for r in roles for tok in (f"--{r.replace('_', '-')}", f"{{in.{r}{'?' if r in opt_roles else ''}}}")), *(tok for pn in sorted(pdefaults) for tok in (f"--{pn.replace('_', '-')}", f"{{param.{pn}}}")), "--out", "{out.dir}")
        res = {**_DEFAULT_SCRIPT_RESOURCES, **(spec_doc.get("resources") if isinstance(spec_doc.get("resources"), Mapping) else {})}
        gpu_res = dict(spec_doc["gpu_resources"]) if isinstance(spec_doc.get("gpu_resources"), Mapping) else {}
        env_id, env_py = (str(spec_doc.get("env_id") or "") or None), None
        if env_id:
            site_envs = load_site_environments()
            if env_id not in site_envs:
                raise SchemaInvalid(f"unknown env_id {env_id!r} declared in {p.name}")
            env_py = str(site_envs[env_id].get("python") or "") or None
        return MethodSpec(
            method_id=cap_ref, capability_version=cap_ref, description=str(spec_doc.get("description") or f"Single-file script {p.name}"),
            argv_template=_with_gx_out_dir(argv), entry_script=p, env_python=env_py or resolve_default_science_python(),
            launch_env={"PYTHONPATH": os.pathsep.join([str(p.parent), *domain_library_paths()]), "GX_WORK_DIR": str(p.parent), "GX_HARNESS_ROOT": str(harness_root())},
            input_roles=tuple(roles), optional_roles=frozenset(opt_roles), expected_outputs=tuple(outs), output_types=otypes,
            parameter_defaults=pdefaults, resources=res, gpu_resources=gpu_res, code_closure=eff_closure, source_mode="script",
            package_id=cap_id, package_version=cap_ver, package_sha=eff_pkg_sha,
            method_card=dict(spec_doc.get("method_card") or {}) if isinstance(spec_doc.get("method_card"), Mapping) else {},
            input_slots=dict(spec_doc.get("input_slots") or {}) if isinstance(spec_doc.get("input_slots"), Mapping) else {},
            env_id=env_id, reusable=("item_only" if spec_doc.get("reusable") == "item_only" else bool(spec_doc.get("reusable", False))),
            tier=str(spec_doc.get("tier") or "").strip().lower(), origin=origin,
            local_deps=dep_hashes, ext_deps=ext_dep_hashes, local_dep_bytes=dep_bytes, entry_bytes=raw,
        )

    src_text = raw.decode("utf-8", errors="ignore")
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", p.stem).strip("_") or "script"
    roles = list(dict.fromkeys(str(r) for r in input_roles))
    _flag = lambda n: (f"--{n}" if "_" in n and f"--{n}" in src_text and f"--{n.replace('_', '-')}" not in src_text else f"--{n.replace('_', '-')}")
    a = ["{env.python}", "-B", "{entry_script}", *(t for r in roles for t in (_flag(r), f"{{in.{r}?}}")), *(t for pn in dict.fromkeys(str(k) for k in param_names) for t in (_flag(pn), f"{{param.{pn}}}")), *(["--out", "{out.dir}"] if "--out" in src_text else [])]
    return MethodSpec(
        method_id=p.name, capability_version=f"{stem}@local", description=f"Local Python script {p.name}",
        argv_template=_with_gx_out_dir(a), entry_script=p, env_python=resolve_default_science_python(),
        launch_env={"PYTHONPATH": os.pathsep.join([str(p.parent), *domain_library_paths()]), "GX_WORK_DIR": str(p.parent)},
        input_roles=tuple(roles), optional_roles=frozenset(roles), expected_outputs=(),
        resources=dict(_DEFAULT_SCRIPT_RESOURCES), code_closure=eff_closure, source_mode="script",
        package_id=stem, package_version="local", package_sha=eff_pkg_sha, origin=origin,
        local_deps=dep_hashes, ext_deps=ext_dep_hashes, local_dep_bytes=dep_bytes, entry_bytes=raw,
    )


class UnifiedCatalog:
    """Single source of truth for discovery (`search`) and execution (`resolve`): every found method is runnable."""

    def __init__(self, *, load_installed: bool = True, work_dir: Path | None = None) -> None:
        self._work_dir = Path(work_dir).resolve() if work_dir else None
        self._methods: dict[str, MethodSpec] = {}
        self._callables: dict[str, tuple[Callable[..., Any], dict[str, Any]]] = {}
        self._station_spec_cache: dict[tuple[str, int, int], MethodSpec] = {}
        self._libs_loaded = False
        self._load_installed = load_installed

    def _ensure_library_methods(self) -> None:
        """Load zero-ceremony single-file scientific methods from gx_libs/methods/ (require GX_METHOD_SPEC)."""
        if self._libs_loaded or not self._load_installed:
            return
        self._libs_loaded = True
        mdir = harness_root() / "gx_libs" / "methods"
        if mdir.is_dir():
            for pyf in sorted(mdir.rglob("*.py")):
                if any(part.startswith("_") for part in pyf.relative_to(mdir).parts):
                    continue
                try:
                    sp = load_python_script_spec(pyf, require_spec=True, origin="builtin")
                    if sp is not None and sp.method_id not in self._methods:
                        self._methods[sp.method_id] = sp
                except Exception:
                    continue

    def _station_methods(self, *, allow_station: bool = True) -> dict[str, MethodSpec]:
        """Dynamically scan `GX_PACK_PATHS` (Layer 2) and `$GX_STATION_HOME/station_memory/methods/` (Layer 3).

        Precedence: built-in (Layer 1) > external packs (Layer 2) > station_memory (Layer 3); family anti-hijack enforced.
        """
        if not self._load_installed:
            return {}
        self._ensure_library_methods()
        claimed_bases = {mid.split("@", 1)[0].lower() for mid in self._methods}
        claimed_bases |= {(sp.package_id or "").lower() for sp in self._methods.values() if sp.package_id}
        out: dict[str, MethodSpec] = {}
        cur_origin: str | None = None
        origin_bases: set[str] = set()
        for pyf, origin, _trusted in discover_pack_method_files(allow_station=allow_station, include_builtin=False):
            if origin != cur_origin:
                claimed_bases |= origin_bases
                origin_bases = set()
                cur_origin = origin
            try:
                st = pyf.stat()
            except OSError:
                continue
            ckey = (str(pyf), int(st.st_mtime_ns), int(st.st_size))
            sp = self._station_spec_cache.get(ckey)
            if sp is not None and (sp.local_deps or sp.ext_deps):
                try:
                    for rel_d, exp_h in sp.local_deps.items():
                        dp = (pyf.parent / rel_d).resolve()
                        if not dp.is_file() or hashlib.sha256(dp.read_bytes()).hexdigest() != exp_h:
                            sp = None
                            break
                    if sp is not None:
                        for abs_d, exp_h in sp.ext_deps.items():
                            dp = Path(abs_d)
                            if not dp.is_file() or hashlib.sha256(dp.read_bytes()).hexdigest() != exp_h:
                                sp = None
                                break
                except OSError:
                    sp = None
            if sp is None:
                try:
                    sp = load_python_script_spec(pyf, require_spec=True, origin=origin)
                except Exception:
                    continue
                if sp is None:
                    continue
                self._station_spec_cache[ckey] = sp
            mbase_low = sp.method_id.split("@", 1)[0].lower()
            pkg_low = (sp.package_id or "").lower()
            if mbase_low in claimed_bases or (pkg_low and pkg_low in claimed_bases):
                continue
            origin_bases.add(mbase_low)
            if pkg_low:
                origin_bases.add(pkg_low)
            if sp.method_id not in out:
                out[sp.method_id] = sp
        return out

    def _all_methods(self, *, allow_station: bool = True) -> dict[str, MethodSpec]:
        self._ensure_library_methods()
        st_methods = self._station_methods(allow_station=allow_station)
        if not st_methods:
            return self._methods
        return {**st_methods, **self._methods}

    def add_tool(self, name: str, fn: Callable[..., Any], *, description: str = "", kind: str = "tool") -> dict[str, Any]:
        meta = {"id": name, "kind": kind, "description": description or ((fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else "")}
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
        return self._callables[name][0] if name in self._callables else None

    def _lookup_in_pool(self, name: str, pool: Mapping[str, MethodSpec]) -> MethodSpec | None:
        if name in pool:
            return pool[name]
        matches = sorted((m for mid, m in pool.items() if mid.split("@", 1)[0] == name), key=lambda m: _version_sort_key(m.capability_version))
        return matches[-1] if matches else None

    def resolve_method(
        self,
        name: str,
        *,
        work_dir: Path | None = None,
        input_roles: Sequence[str] = (),
        param_names: Sequence[str] = (),
        allow_station: bool = True,
    ) -> MethodSpec | None:
        if name in self._methods:
            return self._methods[name]
        wdir = work_dir or self._work_dir
        cand = Path(name) if (Path(name).is_absolute() or wdir is None) else (wdir / name)
        if cand.suffix == ".py" and cand.is_file():
            return load_python_script_spec(cand, input_roles=input_roles, param_names=param_names)
        if wdir is not None and not name.endswith(".py") and (cand_py := wdir / f"{name}.py").is_file():
            return load_python_script_spec(cand_py, input_roles=input_roles, param_names=param_names)
        self._ensure_library_methods()
        if (builtin := self._lookup_in_pool(name, self._methods)) is not None:
            return builtin
        return self._lookup_in_pool(name, self._station_methods(allow_station=allow_station))

    def describe_method(self, name: str, *, work_dir: Path | None = None, allow_station: bool = True) -> dict[str, Any] | None:
        if name in self._callables:
            return dict(self._callables[name][1])
        spec = self.resolve_method(name, work_dir=work_dir, allow_station=allow_station)
        return spec.to_detail() if spec is not None else None

    def _dedup_methods(self, *, allow_station: bool = True) -> list[tuple[MethodSpec, list[str]]]:
        groups: dict[str, list[MethodSpec]] = {}
        for spec in self._all_methods(allow_station=allow_station).values():
            groups.setdefault(spec.method_id.split("@", 1)[0], []).append(spec)
        return [
            (specs[-1], [s.capability_version for s in specs])
            for base in sorted(groups)
            for specs in (sorted(groups[base], key=lambda m: _version_sort_key(m.capability_version)),)
        ]

    def compatible_methods_for(
        self, *, object_type: str | None = None, media_type: str | None = None, filename: str | None = None,
        json_schema: str | None = None, limit: int = 8, only_general: bool = False, allow_station: bool = True,
    ) -> list[dict[str, Any]]:
        """Suggest compatible downstream methods by object_type, JSON schema, media_type, or file extension."""
        if not self._load_installed:
            return []
        self._ensure_library_methods()
        aliases, overlay_slots = _schema_compatibility()
        ot, js, mt = (object_type or "").strip().lower(), (json_schema or "").strip().lower(), (media_type or "").strip().lower()
        ext = Path(filename).suffix.lower().lstrip(".") if filename else ""
        dman = _load_domain_manifests(allow_station=allow_station)
        fmt_map: dict[str, set[str]] = {"csv": {"csv", "table"}, "tsv": {"tsv", "table"}, "xlsx": {"xlsx", "table"}}
        for dext, dtoks in (dman["format_map"] or {}).items():
            fmt_map.setdefault(dext, set()).update(dtoks)
        primary_types: set[str] = set()
        for t in (ot, js):
            if t and t not in ("gx.fetched/1", "gx.work_output/1", "gx.local_input/1", "gx.continuation_data/1"):
                primary_types.add(t)
                primary_types |= aliases.get(t, set())
        if primary_types:
            toks = set(primary_types)
        else:
            toks = set(fmt_map.get(ext, ()))
            for mtok, mvals in (dman["media_tokens"] or {}).items():
                if mtok in mt:
                    toks.update(mvals)
        if not toks:
            return []
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for spec, _ in self._dedup_methods(allow_station=allow_station):
            if only_general and spec.tier != "general":
                continue
            mbase = spec.method_id.split("@", 1)[0].lower()
            stypes = {str(s.get("object_type") or "").lower() for s in (spec.input_slots or {}).values() if isinstance(s, Mapping) and s.get("object_type")} | overlay_slots.get(mbase, set())
            expanded_stypes = set(stypes)
            for st in list(stypes):
                expanded_stypes |= aliases.get(st, set())
            ad_blob = json.dumps((spec.method_card or {}).get("applicable_domain") or {}, ensure_ascii=False).lower()
            sc = (60 if primary_types and (primary_types & expanded_stypes) else 0) + sum(
                30 if t in expanded_stypes else (10 if len(t) >= 3 and t in ad_blob else 0) for t in toks
            )
            if sc > 0:
                if spec.tier == "general":
                    sc += 25
                scored.append((-sc, spec.method_id, {"id": spec.method_id, "family": (spec.method_card or {}).get("family"), "inputs": list(spec.input_roles), "description": spec.description[:120]}))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [x[2] for x in scored[:max(1, min(30, int(limit)))]]

    def _discover_workspace_scripts(self, extra_work_dirs: Sequence[Path] = ()) -> list[dict[str, Any]]:
        """Discover executable/scientific scripts across work/, work/out/, and ancestor runs."""
        exts = {".py", ".cpp", ".cc", ".c", ".sh", ".r", ".jl"}
        out: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        dirs: list[tuple[Path, str]] = []
        if self._work_dir and self._work_dir.is_dir():
            dirs.append((self._work_dir, ""))
        for idx, ad in enumerate(extra_work_dirs, start=1):
            p_ad = Path(ad)
            if p_ad.is_dir() and (not self._work_dir or p_ad.resolve() != self._work_dir.resolve()):
                dirs.append((p_ad, f"prev{idx}:"))
        for base, prefix in dirs:
            for sr in [base] + ([base / "out"] if (base / "out").is_dir() else []):
                for f in sorted(sr.iterdir()):
                    if not f.is_file() or f.name.startswith(".") or f.suffix.lower() not in exts:
                        continue
                    rstr = str(f.resolve())
                    if rstr in seen_paths:
                        continue
                    seen_paths.add(rstr)
                    rel = f.relative_to(base).as_posix()
                    out.append({"id": f"{prefix}{rel}", "kind": "script", "path": rstr, "description": f"Workspace script {prefix}{rel}"})
        return out

    def search(
        self, *, query: str | None = None, kind: str | None = None, limit: int = 30,
        extra_work_dirs: Sequence[Path] = (), compact: bool = False, allow_station: bool = True,
        ambient: bool = False,
    ) -> list[dict[str, Any]]:
        kn = {
            "skills": "skill", "methods": "method", "scripts": "script", "tools": "tool",
            "libraries": "library", "databases": "database", "plugin": "plugins",
        }.get((kind or "").strip().lower(), (kind or "").strip().lower() or None)
        self._ensure_library_methods()
        q = (query or "").strip().lower()
        front_items: list[dict[str, Any]] = []
        if kn in (None, "tool", "mcp", "method"):
            front_items.extend(dict(meta) for _, (_, meta) in sorted(self._callables.items()))
        if kn in (None, "library", "object", "bridge") and (q or not compact):
            front_items.extend(dict(lib) for lib in _direct_libraries() if kn in (None, "library", lib["kind"]))
        script_items = self._discover_workspace_scripts(extra_work_dirs) if kn in (None, "method", "script") else []
        method_items: list[dict[str, Any]] = []
        if kn in (None, "method", "plugins"):
            fmt = (lambda sp: sp.to_compact_summary()) if compact else (lambda sp: {"kind": "method", **sp.to_summary()})
            if "@" in q:
                pool = self._all_methods(allow_station=allow_station)
                method_items = [{**fmt(pool[m]), "_meta": pool[m]} for m in sorted(pool)]
            else:
                deduped = self._dedup_methods(allow_station=allow_station)
                deduped.sort(key=lambda pair: (0 if pair[0].tier == "general" else 1, pair[0].method_id))
                method_items = [{**fmt(sp), **({"versions": vs} if len(vs) > 1 else {}), "_meta": sp} for sp, vs in deduped]
        skill_items = discover_optional_skills(include_keywords=bool(q), allow_station=allow_station) if (kn == "skill" or (kn is None and q)) else []
        db_items = discover_databases(include_keywords=bool(q), allow_station=allow_station) if (kn in ("database", "plugins") or (kn is None and q)) else []
        clean = lambda it: {k: v for k, v in it.items() if not k.startswith("_")}

        if q:
            all_items = [*front_items, *method_items, *script_items, *db_items, *skill_items]
            if "@" in q:
                exact = [clean(it) for it in all_items if str(it.get("id") or "").lower() == q]
                if exact:
                    return exact[:limit]
            dman = _load_domain_manifests(allow_station=allow_station)
            _tok_re = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")
            raw_toks = _tok_re.findall(q) or [t for t in re.split(r"[\s/_.,;:+()-]+", q) if t]
            _stops = frozenset({"a", "an", "the", "for", "and", "or", "of", "to", "in", "on", "with", "from", "by", "at", "is", "as"})
            if len(raw_toks) > 1:
                raw_toks = [t for t in raw_toks if (len(t) > 1 or ord(t[0]) > 127) and t not in _stops] or raw_toks
            raw_tok_set = set(raw_toks)
            base_exp = [
                *raw_toks,
                *(val for t in raw_toks for suf, val in dman["suffix_aliases"].items() if len(t) > len(suf) + 2 and t.endswith(suf)),
            ]
            def _stem_group(tok: str) -> list[str]:
                return [
                    tok,
                    *(
                        (tok[:-5],) if len(tok) > 7 and tok.endswith("ation")
                        else (tok[:-3],) if len(tok) > 5 and tok.endswith("ing")
                        else (tok[:-3] + "y",) if len(tok) > 5 and tok.endswith("ies")
                        else (tok[:-2],) if len(tok) > 4 and tok.endswith(("ed", "es"))
                        else (tok[:-1],) if len(tok) > 3 and tok.endswith("s")
                        else ()
                    ),
                ]
            base_groups = [_stem_group(tok) for tok in dict.fromkeys(base_exp)]
            scoped_hits: list[tuple[str, str, frozenset[str], frozenset[str], list[list[str]]]] = []
            for entry in dman.get("scoped_search_aliases") or ():
                atoks: list[str] = []
                for ak, av in (entry.get("aliases") or {}).items():
                    has_cjk = any(ord(ch) > 127 for ch in ak)
                    matched = (ak in q) if has_cjk else (ak in raw_tok_set or (" " in ak and ak in q))
                    if matched:
                        atoks.extend(t for t in av.split() if t)
                if atoks:
                    scoped_hits.append((
                        str(entry.get("origin") or "builtin"),
                        str(entry.get("domain") or ""),
                        frozenset(str(x).lower() for x in (entry.get("prefixes") or ()) if str(x)),
                        frozenset(str(x).lower() for x in (entry.get("scope_tokens") or ()) if str(x)),
                        [_stem_group(t) for t in dict.fromkeys(atoks)],
                    ))

            def _alias_applies(
                it_obj: Mapping[str, Any], sp_obj: Any, orig_s: str, dom_s: str, pref_s: frozenset[str], stok_s: frozenset[str]
            ) -> bool:
                if dom_s == "general" and orig_s == "builtin":
                    return True
                if isinstance(sp_obj, MethodSpec):
                    if orig_s != "builtin":
                        return sp_obj.origin == orig_s
                    if sp_obj.origin != "builtin":
                        return False
                    mid_l = sp_obj.method_id.lower()
                    if (dom_s and (mid_l.startswith(f"{dom_s}-") or mid_l.startswith(f"{dom_s}_"))) or any(mid_l.startswith(p) for p in pref_s):
                        return True
                    if dom_s and sp_obj.entry_script is not None and dom_s in {pt.lower() for pt in sp_obj.entry_script.parts}:
                        return True
                    return bool(dom_s and dom_s in str((sp_obj.method_card or {}).get("family") or "").lower())
                it_txt = f"{it_obj.get('id') or ''} {it_obj.get('title') or ''} {it_obj.get('description') or ''} {it_obj.get('_keywords') or ''}".lower()
                if orig_s != "builtin":
                    return str(it_obj.get("origin") or "") == orig_s or (bool(dom_s) and dom_s in it_txt)
                return (not dom_s) or (dom_s in it_txt) or any(p in it_txt for p in pref_s) or any(tk in it_txt for tk in stok_s)

            want_skill = q in ("skill", "skills") or bool({"skill", "skills"} & raw_tok_set)

            def _tok_match(cands: Sequence[str], tok_set: set[str], raw_blob: str) -> bool:
                for c in cands:
                    if not c:
                        continue
                    if any(ord(ch) > 127 for ch in c):
                        if c in raw_blob:
                            return True
                    elif c in tok_set:
                        return True
                    elif len(c) >= 5 and any(t.startswith(c) or c.startswith(t) for t in tok_set if len(t) >= 5):
                        return True
                return False

            scored: list[tuple[int, str, dict[str, Any]]] = []
            for it in all_items:
                iid = str(it.get("id") or "").lower()
                sp = it.get("_meta")
                tok_groups = list(base_groups)
                for orig_s, dom_s, pref_s, stok_s, agroups in scoped_hits:
                    if _alias_applies(it, sp, orig_s, dom_s, pref_s, stok_s):
                        tok_groups.extend(agroups)
                desc_parts = [str(it.get("description") or ""), str(it.get("title") or ""), str(it.get("_keywords") or "")]
                dom_parts: list[str] = [iid]
                amb_parts: list[str] = []
                if isinstance(sp, MethodSpec):
                    mc = sp.method_card or {}
                    ad_raw = mc.get("applicable_domain")
                    ad_txt = " ".join(str(x) for v in (ad_raw.values() if isinstance(ad_raw, Mapping) else ()) for x in (v if isinstance(v, (list, tuple)) else [v]))
                    gpu_toks = "gpu cuda" if (sp.resources.get("gpu") or sp.gpu_resources) else ""
                    amb_parts.append(ad_txt)
                    dom_parts.extend([
                        str(mc.get("family") or ""),
                        str(mc.get("mechanism") or ""),
                        str(mc.get("estimator") or ""),
                        ad_txt,
                        " ".join(sp.input_roles),
                        " ".join(str(s.get("object_type") or "") for s in (sp.input_slots or {}).values() if isinstance(s, Mapping)),
                        " ".join(str(v) for v in (sp.output_types or {}).values()),
                    ])
                    desc_parts.append(gpu_toks)
                dom_blob = " ".join(dom_parts).lower()
                full_blob = f"{dom_blob} {' '.join(desc_parts)}".lower()
                iid_toks = set(_tok_re.findall(iid))
                full_toks = set(_tok_re.findall(full_blob))
                if ambient and isinstance(sp, MethodSpec):
                    amb_blob = " ".join(amb_parts).lower()
                    amb_toks = set(_tok_re.findall(amb_blob))
                    iid_base = iid.split("@", 1)[0]
                    has_dom_hit = (iid == q) or (iid_base in q) or any(
                        _tok_match(cs, amb_toks, amb_blob) for cs in tok_groups
                    )
                    if not has_dom_hit:
                        continue
                sc = (50 if want_skill and it.get("kind") == "skill" else 0) + (100 if iid == q else (40 if q in iid else 0))
                for cs in tok_groups:
                    if _tok_match(cs, iid_toks, iid):
                        sc += 12
                    elif _tok_match(cs, full_toks, full_blob):
                        sc += 8
                if sc > 0:
                    scored.append((-sc, iid, clean(it)))
            scored.sort(key=lambda x: (x[0], x[1]))
            return [x[2] for x in scored][:limit]

        if kn in ("skill", "script", "database"):
            src_list = skill_items if kn == "skill" else (script_items if kn == "script" else db_items)
            return [clean(x) for x in src_list[:limit]]
        if kn == "plugins":
            return [clean(x) for x in [*db_items, *method_items][:limit]]
        out = [clean(x) for x in front_items[:limit]]
        rem = max(0, limit - len(out))
        if not rem:
            return out
        if method_items and script_items:
            m_q = min(len(method_items), max(rem - len(script_items), (rem + 1) // 2))
            s_q = min(len(script_items), rem - m_q)
            m_q = min(len(method_items), rem - s_q)
            return [*out, *(clean(x) for x in method_items[:m_q]), *(clean(x) for x in script_items[:s_q])][:limit]
        return [*out, *(clean(x) for x in method_items[:rem]), *(clean(x) for x in script_items[: max(0, rem - len(method_items))])][:limit]


def build_ambient_station_snapshot(
    catalog: UnifiedCatalog, *, gpu_allocator: Any = None, task: str = "", store: Any = None, run_id: str | None = None
) -> str:
    return _build_ambient_station_snapshot_impl(
        catalog, gpu_allocator=gpu_allocator, task=task, store=store, run_id=run_id, site_envs_fn=load_site_environments
    )
