"""Truth-safe, R15-linked Station Memory for GX v3 (`calibration/*.jsonl` + `promoted/`, zero prose folklore)."""
from __future__ import annotations

import hashlib, math, os, re, sqlite3, subprocess, tempfile, uuid
from pathlib import Path
from typing import Any, Mapping

from ..errors import SchemaInvalid
from ..v2.artifacts import ArtifactStore
from ..v2.store import Store, strict_json_dumps, strict_json_loads
from .evidence import resolve_validity, verify_external_origin_live
from .materials import load_rows_from_material

_QUANT_METRICS: frozenset[str] = frozenset({"mae", "mae_kcal", "rmse", "rmse_kcal", "pearson_r", "spearman_r", "r", "rho", "r2"})


def station_memory_dir(station_home: Path | str | None = None) -> Path | None:
    raw = str(station_home) if station_home is not None else os.environ.get("GX_STATION_HOME")
    return (Path(raw).expanduser().resolve() / "station_memory") if raw and str(raw).strip() else None


def _safe_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]+", "_", str(name or "").strip()).strip("_") or "unknown"


def _verify_ref_in_db(db_p: Path, run_id: str, edges: list[dict[str, Any]], expected_shas: Mapping[str, str] | None = None) -> tuple[str, list[str]]:
    if not db_p.is_file() or not (db_p.parent / "objects" / "blobs").is_dir(): return "UNASSESSED", [f"source_db_missing:{db_p}"]
    ro: sqlite3.Connection | None = None
    try:
        ro = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
        ro.row_factory = sqlite3.Row
        st_ro = Store(db_p, ro)
        ar_ro = ArtifactStore(st_ro, db_p.parent / "objects")
        for ref_k, want_sha in (expected_shas or {}).items():
            if (art := ar_ro.verify(ref_k, run_id=run_id)) and want_sha and art.sha256 != want_sha: return "UNASSESSED", [f"sha_mismatch:{ref_k}"]
        return resolve_validity(st_ro, ar_ro, [run_id], edges)[:2]
    except Exception as exc: return "UNASSESSED", [f"origin_verify_error:{type(exc).__name__}"]
    finally:
        if ro is not None: ro.close()


def _is_partial_summary_artifact(artifacts: ArtifactStore, ref: str, run_id: str, *, out_name: str = "") -> bool:
    try:
        art, bp = artifacts.describe(ref, run_id=run_id), artifacts.blob_path(ref, run_id=run_id)
        with bp.open("rb") as fh: head = fh.read(4096)
        on_l = (out_name or "").lower()
        if on_l.endswith(".jsonl") or (not on_l.endswith(".json") and head.lstrip().startswith(b"{") and b"\n{" in head):
            with bp.open("r", encoding="utf-8") as fh:
                return any(ln.strip() and str(strict_json_loads(ln, require_object=True).get("status") or "").upper() in ("PARTIAL", "FAILED") for ln in fh)
        if not ("json" in (art.media_type or "").lower() or on_l.endswith(".json") or head[:32].lstrip().startswith(b"{")):
            return False
        doc = strict_json_loads(bp.read_bytes(), require_object=True)
        return str(doc.get("status") or "").upper() in ("PARTIAL", "FAILED") or int(doc.get("n_failed") or 0) > 0
    except Exception:
        return True


def _extract_aligned_pairs(
    p_path: Path, p_mt: str, t_path: Path, t_mt: str, *,
    prediction_column: str | None = None, truth_column: str | None = None, key_column: str | None = None,
) -> list[tuple[float, float]] | None:
    try:
        p_rows, t_rows = load_rows_from_material(p_path, media_type=p_mt), load_rows_from_material(t_path, media_type=t_mt)
    except Exception:
        return None
    if not (p_rows and t_rows): return None
    def _num(v: Any) -> float | None:
        if v is None or isinstance(v, bool): return None
        try:
            f = float(v)
            return f if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None
    p_keys = list(dict.fromkeys(k for r in p_rows for k in r))
    t_keys = list(dict.fromkeys(k for r in t_rows for k in r))
    shared = [k for k in p_keys if k in t_keys]
    is_id_col = lambda k: (kl := k.strip().lower()) in ("id", "variant_id", "variant", "item_id", "sample_id", "name", "key") or kl.endswith("_id")
    is_uniq = lambda k: len({str(r.get(k)).strip() for r in p_rows if r.get(k) is not None}) == len(p_rows) and len({str(r.get(k)).strip() for r in t_rows if r.get(k) is not None}) == len(t_rows)
    if key_column is not None:
        if key_column not in shared or not is_uniq(key_column): return None
        key_col = key_column
    else:
        uniq_ids = [k for k in shared if is_id_col(k) and is_uniq(k)]
        uniq_nonnum = [k for k in shared if any(_num(r.get(k)) is None for r in p_rows) and is_uniq(k)]
        cands = uniq_ids or uniq_nonnum
        if len(cands) > 1: return None
        key_col = cands[0] if len(cands) == 1 else None
    skip_k = ({key_col} if key_col else set()) | {k for k in (*p_keys, *t_keys) if is_id_col(k)}
    p_nums = [k for k in p_keys if k not in skip_k and any(_num(r.get(k)) is not None for r in p_rows)]
    t_nums = [k for k in t_keys if k not in skip_k and any(_num(r.get(k)) is not None for r in t_rows)]
    p_col = prediction_column if (prediction_column and prediction_column in p_keys) else (p_nums[0] if len(p_nums) == 1 else None)
    t_col = truth_column if (truth_column and truth_column in t_keys) else (t_nums[0] if len(t_nums) == 1 else None)
    if not (p_col and t_col): return None
    if key_col:
        t_map = {str(r[key_col]).strip(): _num(r.get(t_col)) for r in t_rows if r.get(key_col) is not None}
        pairs = [(pv, tv) for r in p_rows if r.get(key_col) is not None and (pv := _num(r.get(p_col))) is not None and (tv := t_map.get(str(r[key_col]).strip())) is not None]
    else:
        pairs = [(pv, tv) for pr, tr in zip(p_rows, t_rows) if (pv := _num(pr.get(p_col))) is not None and (tv := _num(tr.get(t_col))) is not None]
    return pairs or None


def _compute_metric(metric: str, pairs: list[tuple[float, float]]) -> float | None:
    m = metric.strip().lower()
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    n = len(pairs)
    if m in ("mae", "mae_kcal"):
        return sum(abs(x - y) for x, y in pairs) / n
    if m in ("rmse", "rmse_kcal"):
        return math.sqrt(sum((x - y) ** 2 for x, y in pairs) / n)
    if m in ("pearson_r", "spearman_r", "r", "rho"):
        if n < 2:
            return None
        try:
            from scipy.stats import pearsonr, spearmanr
            if len(set(xs)) <= 1 or len(set(ys)) <= 1:
                return 0.0
            stat = spearmanr(xs, ys).statistic if m in ("spearman_r", "rho") else pearsonr(xs, ys).statistic
            val = float(stat)
            return val if math.isfinite(val) else 0.0
        except ImportError:
            if m in ("spearman_r", "rho"):
                return None
            if len(set(xs)) <= 1 or len(set(ys)) <= 1:
                return 0.0
            mx, my = sum(xs) / n, sum(ys) / n
            den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
            return (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den) if den > 0.0 else 0.0
    if m == "r2":
        my = sum(ys) / n
        sst = sum((y - my) ** 2 for y in ys)
        return (1.0 - sum((x - y) ** 2 for x, y in pairs) / sst) if sst > 1e-12 else None
    return None


def verify_calibration_entry_live(entry: Mapping[str, Any], *, expected_method_sha: str | None = None) -> tuple[str, list[str]]:
    """Fail-closed live R15 check across prediction, truth, method SHA, job status, and cross-project ancestors."""
    if entry.get("schema") != "gx.station_calibration/1":
        return "UNASSESSED", ["invalid_calibration_schema"]
    if expected_method_sha and str(entry.get("method_sha") or "") != str(expected_method_sha):
        return "STALE_METHOD", ["method_sha_changed"]
    src_db, src_run = entry.get("source_db"), str(entry.get("source_run") or "")
    p_ref, t_ref = str(entry.get("prediction_ref") or ""), str(entry.get("truth_ref") or "")
    if not (src_db and src_run and p_ref and t_ref) or p_ref == t_ref or not entry.get("record_sha256"):
        return "UNASSESSED", ["incomplete_or_unsigned_calibration_provenance"]
    body_no_sig = {k: v for k, v in entry.items() if k != "record_sha256"}
    if hashlib.sha256(strict_json_dumps(body_no_sig).encode("utf-8")).hexdigest() != str(entry["record_sha256"]):
        return "UNASSESSED", ["calibration_record_tampered"]
    if entry.get("source_job"):
        jst, jreasons, _ = verify_external_origin_live(entry, require_job=True)
        if jst != "VALID":
            return jst, jreasons
    edges = [
        {"origin_run": src_run, "ref": p_ref, **({"row_id": str(entry["prediction_row_id"])} if entry.get("prediction_row_id") else {})},
        {"origin_run": src_run, "ref": t_ref, **({"row_id": str(entry["truth_row_id"])} if entry.get("truth_row_id") else {})},
        *(dict(e) for e in (entry.get("extra_edges") or ()) if isinstance(e, Mapping)),
    ]
    return _verify_ref_in_db(Path(str(src_db)), src_run, edges, expected_shas={p_ref: str(entry.get("prediction_sha") or ""), t_ref: str(entry.get("truth_sha") or "")})


def record_calibration(
    station_home: Path | str | None, *, store: Store, artifacts: ArtifactStore, run_id: str,
    method_id: str, method_sha: str, scope: str, metric: str, value: float | None = None,
    prediction_ref: str, truth_ref: str, unit: str = "", n_samples: int | None = None,
    outcome: str = "calibrated", source_job: str | None = None,
    prediction_row_id: str | None = None, truth_row_id: str | None = None,
    prediction_column: str | None = None, truth_column: str | None = None, key_column: str | None = None,
) -> dict[str, Any]:
    mdir = station_memory_dir(station_home)
    if mdir is None:
        raise SchemaInvalid("GX_STATION_HOME is not configured")
    if prediction_ref == truth_ref:
        raise SchemaInvalid("prediction_ref and truth_ref must be distinct artifacts")
    p_art, t_art = artifacts.verify(prediction_ref, run_id=run_id), artifacts.verify(truth_ref, run_id=run_id)
    if _is_partial_summary_artifact(artifacts, p_art.ref, run_id):
        raise SchemaInvalid("refusing to record calibration from PARTIAL or corrupt batch summary")
    edges = [
        {"origin_run": run_id, "ref": p_art.ref, **({"row_id": prediction_row_id} if prediction_row_id else {})},
        {"origin_run": run_id, "ref": t_art.ref, **({"row_id": truth_row_id} if truth_row_id else {})},
    ]
    st, reasons, _ = resolve_validity(store, artifacts, [run_id], edges)
    if st != "VALID":
        raise SchemaInvalid(f"refusing to record non-VALID calibration ({st}: {reasons})")
    prod_job = str(p_art.origin_ref) if (p_art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND job_id=?", (run_id, str(p_art.origin_ref))).fetchone()) else None
    if source_job and prod_job and str(source_job) != prod_job:
        raise SchemaInvalid(f"source_job {source_job!r} does not match prediction_ref producer {prod_job!r}")
    eff_job, job_extra = prod_job or (str(source_job) if source_job else None), {}
    if eff_job:
        jrow = store.conn.execute("SELECT status, science_key, completion_ref FROM jobs WHERE run_id=? AND job_id=?", (run_id, eff_job)).fetchone()
        if not jrow or str(jrow["status"]) != "SUCCEEDED" or not jrow["completion_ref"]:
            raise SchemaInvalid(f"source_job {eff_job!r} is not SUCCEEDED")
        comp = artifacts.read_json(str(jrow["completion_ref"]), run_id=run_id)
        omap = comp.get("outputs") if isinstance(comp, Mapping) and isinstance(comp.get("outputs"), Mapping) else {}
        if source_job and not any(isinstance(ent, Mapping) and ent.get("artifact_ref") == p_art.ref for ent in omap.values()):
            raise SchemaInvalid(f"prediction_ref {p_art.ref!r} is not an output of source_job {eff_job!r}")
        if any(isinstance(ent, Mapping) and ent.get("artifact_ref") and _is_partial_summary_artifact(artifacts, str(ent["artifact_ref"]), run_id, out_name=str(on)) for on, ent in omap.items()):
            raise SchemaInvalid(f"source_job {eff_job!r} produced a PARTIAL or corrupt batch output")
        job_extra = {"science_key": str(jrow["science_key"] or ""), "outputs": {str(k): {"sha256": str(v.get("sha256") or "")} for k, v in omap.items() if isinstance(v, Mapping)}}
    pairs = _extract_aligned_pairs(artifacts.blob_path(p_art.ref, run_id=run_id), p_art.media_type, artifacts.blob_path(t_art.ref, run_id=run_id), t_art.media_type, prediction_column=prediction_column, truth_column=truth_column, key_column=key_column)
    comp_val = _compute_metric(metric, pairs) if pairs else None
    if metric.strip().lower() in _QUANT_METRICS and comp_val is None:
        raise SchemaInvalid(f"calibration metric {metric!r} requires aligned numeric prediction/truth tables for host verification")
    if pairs is not None:
        if n_samples is not None and int(n_samples) != len(pairs):
            raise SchemaInvalid(f"calibration n_samples={n_samples} contradicts sealed tables ({len(pairs)} aligned pairs)")
        n_samples = len(pairs)
        if comp_val is not None:
            if value is not None and abs(float(value) - comp_val) > max(1e-3, 1e-2 * abs(comp_val)):
                raise SchemaInvalid(f"calibration {metric}={value} contradicts sealed tables (computed {comp_val:.4f}, n={len(pairs)})")
            value = round(comp_val, 5)
    elif value is None:
        raise SchemaInvalid("record_calibration requires numeric value")
    rec: dict[str, Any] = {
        "schema": "gx.station_calibration/1", "method_id": str(method_id), "method_sha": str(method_sha),
        "scope": str(scope), "metric": str(metric), "value": float(value), "unit": str(unit),
        "n_samples": int(n_samples) if n_samples is not None else None, "outcome": str(outcome),
        "metric_verified": bool(comp_val is not None), "source_db": str(store.path.resolve()),
        "source_run": str(run_id), "source_job": eff_job, "prediction_ref": p_art.ref, "prediction_sha": p_art.sha256,
        "truth_ref": t_art.ref, "truth_sha": t_art.sha256,
        **({"prediction_row_id": str(prediction_row_id)} if prediction_row_id else {}),
        **({"truth_row_id": str(truth_row_id)} if truth_row_id else {}), **job_extra,
    }
    rec["record_sha256"] = hashlib.sha256(strict_json_dumps(rec).encode("utf-8")).hexdigest()
    cdir = mdir / "calibration"
    cdir.mkdir(parents=True, exist_ok=True)
    with (cdir / f"{_safe_key(method_id)}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(strict_json_dumps(rec) + "\n")
    return rec


def query_valid_calibrations(station_home: Path | str | None, *, method_id: str | None = None, expected_method_sha: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
    mdir = station_memory_dir(station_home)
    cdir = (mdir / "calibration") if mdir else None
    if cdir is None or not cdir.is_dir(): return []
    valid: list[dict[str, Any]] = []
    for fp in ([cdir / f"{_safe_key(method_id)}.jsonl"] if method_id else sorted(cdir.glob("*.jsonl"))):
        if not fp.is_file(): continue
        for ln in reversed(fp.read_text(encoding="utf-8", errors="replace").splitlines()):
            if not ln.strip(): continue
            try: doc = strict_json_loads(ln, require_object=True)
            except Exception: continue
            if (not method_id or str(doc.get("method_id") or "") == method_id) and verify_calibration_entry_live(doc, expected_method_sha=expected_method_sha)[0] == "VALID":
                valid.append({k: doc[k] for k in ("method_id", "scope", "metric", "value", "unit", "n_samples", "outcome", "metric_verified", "source_run", "prediction_ref", "truth_ref") if doc.get(k) is not None})
                if len(valid) >= limit: return valid
    return valid


def _verify_promoted_smoke(
    code_bytes: bytes, smoke_inputs: Mapping[str, Any] | None, *, timeout_seconds: float | None = None,
) -> list[str]:
    from .catalog import load_python_script_spec, resolve_default_science_python
    with tempfile.TemporaryDirectory(prefix="gx_prom_smoke_") as td:
        tdir, in_map = Path(td), {}
        mpy, odir = tdir / "method.py", tdir / "out"
        mpy.write_bytes(code_bytes)
        odir.mkdir()
        for role, val in (smoke_inputs or {}).items():
            if isinstance(val, (bytes, bytearray)):
                fp = tdir / f"in_{_safe_key(role)}"
                fp.write_bytes(bytes(val))
                in_map[str(role)] = str(fp)
            else:
                p = Path(str(val)).resolve()
                if not p.is_file(): raise SchemaInvalid(f"promote_method smoke_inputs[{role!r}] not found: {val!r}")
                in_map[str(role)] = str(p)
        spec, raw_t = load_python_script_spec(mpy), list(load_python_script_spec(mpy).argv_template)
        i0 = 2 if (len(raw_t) >= 2 and raw_t[0] == "/usr/bin/env" and raw_t[1].startswith("GX_OUT_DIR=")) else 0
        argv: list[str] = []
        for tok in raw_t[i0:]:
            if tok in ("{python}", "{env.python}"):
                argv.append(spec.env_python or resolve_default_science_python())
            elif tok == "{entry_script}":
                argv.append(str(mpy))
            elif tok == "{out.dir}":
                argv.append(str(odir))
            elif tok.startswith("{in.") and tok.endswith("}"):
                rname = tok[4:-1].rstrip("?")
                if rname not in in_map:
                    if tok.endswith("?}"):
                        if argv and argv[-1].startswith("--"):
                            argv.pop()
                        continue
                    raise SchemaInvalid(f"promote_method requires smoke_inputs[{rname!r}] to verify executability")
                argv.append(in_map[rname])
            elif tok.startswith("{param.") and tok.endswith("}"):
                pk = tok[7:-1]
                if pk not in spec.parameter_defaults:
                    raise SchemaInvalid(f"promote_method missing default for required param {pk!r}")
                argv.append(str(spec.parameter_defaults[pk]))
            else:
                argv.append(tok)
        proc = subprocess.run(
            argv,
            cwd=str(tdir),
            env={**os.environ, "GX_OUT_DIR": str(odir), "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0:
            raise SchemaInvalid(f"promote_method host smoke execution failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}")
        produced = sorted(p.relative_to(odir).as_posix() for p in odir.rglob("*") if p.is_file())
        if missing := [o for o in spec.expected_outputs if o not in produced]:
            raise SchemaInvalid(f"promote_method smoke run missing declared outputs: {missing}")
        return produced


def promote_method(
    station_home: Path | str | None, *, method_id: str, code_bytes: bytes, reproduction_receipt: Mapping[str, Any],
    skill_md: str = "", source_db: Path | str | None = None, source_run: str | None = None, source_ref: str | None = None,
    smoke_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    mdir = station_memory_dir(station_home)
    if mdir is None:
        raise SchemaInvalid("GX_STATION_HOME is not configured")
    if not isinstance(reproduction_receipt, Mapping) or reproduction_receipt.get("passed") is not True or reproduction_receipt.get("exit_code") != 0:
        raise SchemaInvalid("promote_method requires passing reproduction_receipt (passed=True, exit_code=0)")
    has_any_src = any(x is not None for x in (source_db, source_run, source_ref))
    if has_any_src and not (source_db and source_run and source_ref):
        raise SchemaInvalid("promote_method source provenance requires all of source_db, source_run, source_ref")
    src_head: int | None = None
    if has_any_src:
        ek_s = f"ext:{Path(source_db).resolve()}::{source_run}"
        st_s, _, sh_s = verify_external_origin_live({"source_kind": "promoted_origin", "source_db": str(Path(source_db).resolve()), "source_run": str(source_run), "source_ref": str(source_ref)})
        if st_s != "VALID": raise SchemaInvalid(f"promote_method source_ref is not VALID ({st_s})")
        src_head = sh_s.get(f"{ek_s}::{source_ref}", sh_s.get(ek_s))
    produced = _verify_promoted_smoke(code_bytes, smoke_inputs)
    sha = hashlib.sha256(code_bytes).hexdigest()
    pdir = mdir / "promoted" / _safe_key(method_id) / sha[:16]
    pdir.mkdir(parents=True, exist_ok=True)
    prov: dict[str, Any] = {
        "schema": "gx.station_promoted/1", "method_id": str(method_id), "code_sha256": sha,
        "executability_verified": True, "scientific_calibration_separate": True,
        "reproduction_receipt": {**dict(reproduction_receipt), "verified_by_host": True, "outputs_produced": produced},
        **({"source_db": str(Path(source_db).resolve()), "source_run": str(source_run), "source_ref": str(source_ref), **({"source_head": int(src_head)} if src_head is not None else {})} if has_any_src else {}),
    }
    for fname, raw_b in (("method.py", code_bytes), *([("SKILL.md", skill_md.encode("utf-8"))] if skill_md.strip() else []), ("provenance.json", strict_json_dumps(prov).encode("utf-8"))):
        tmp = pdir / f".{fname}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_bytes(raw_b)
        os.replace(tmp, pdir / fname)
    return {"path": str(pdir / "method.py"), **prov}


def discover_promoted_methods(station_home: Path | str | None) -> list[dict[str, Any]]:
    mdir = station_memory_dir(station_home)
    pbase = (mdir / "promoted") if mdir else None
    if pbase is None or not pbase.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for pjson in sorted(pbase.glob("*/*/provenance.json")):
        try:
            prov, mpy = strict_json_loads(pjson.read_bytes(), require_object=True), pjson.parent / "method.py"
            rec = prov.get("reproduction_receipt") if isinstance(prov.get("reproduction_receipt"), Mapping) else {}
            if prov.get("schema") != "gx.station_promoted/1" or not mpy.is_file() or rec.get("passed") is not True or rec.get("exit_code") != 0 or rec.get("verified_by_host") is not True:
                continue
            if hashlib.sha256(mpy.read_bytes()).hexdigest() != str(prov.get("code_sha256") or ""):
                continue
            has_src, src_origin = any(prov.get(k) for k in ("source_db", "source_run", "source_ref")), None
            if has_src:
                if not (prov.get("source_db") and prov.get("source_run") and prov.get("source_ref")):
                    continue
                cand_orig = {"source_kind": "promoted_origin", "source_db": str(prov["source_db"]), "source_run": str(prov["source_run"]), "source_ref": str(prov["source_ref"])}
                st_p, _, sh_p = verify_external_origin_live(cand_orig)
                if st_p != "VALID": continue
                ek = f"ext:{Path(str(prov['source_db'])).resolve()}::{prov['source_run']}"
                sh_v = sh_p.get(f"{ek}::{prov['source_ref']}", sh_p.get(ek))
                src_origin = {**cand_orig, **({"source_head": int(sh_v)} if sh_v is not None else {})}
            out.append({"method_id": str(prov["method_id"]), "path": str(mpy.resolve()), "code_sha256": str(prov["code_sha256"]), "executability_verified": True, "has_skill_md": (pjson.parent / "SKILL.md").is_file(), "source_origin": src_origin})
        except Exception:
            continue
    return out


def count_station_memory(station_home: Path | str | None) -> tuple[int, int]:
    return len(query_valid_calibrations(station_home, limit=1000)), len(discover_promoted_methods(station_home))


_INFRA_FAILURE_KINDS: frozenset[str] = frozenset({"infra_error", "infrastructure", "runtime_error", "tool_error", "oom", "timeout", "network_error"})
_INFRA_TEXT_RE = re.compile(r"\b(out of memory|cuda oom|oom|timed out|timeout|modulenotfounderror|importerror|connection refused|proxy error|sigkill|sigterm|segmentation fault|disk full)\b", re.IGNORECASE)


def register_station_project(station_home: Path | str | None, db_path: Path | str, run_id: str) -> None:
    """Flock-serialized pointer registry (db_path + run_id ONLY; zero prose duplication, SQLite stays single truth)."""
    mdir = station_memory_dir(station_home)
    if mdir is None or not run_id:
        return
    try:
        import fcntl
        mdir.mkdir(parents=True, exist_ok=True)
        lock_p, idx_p = mdir / ".projects.lock", mdir / "projects.json"
        with lock_p.open("a+") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                recs: list[dict[str, str]] = []
                if idx_p.is_file():
                    raw = strict_json_loads(idx_p.read_bytes())
                    if isinstance(raw, list):
                        recs = [r for r in raw if isinstance(r, dict) and r.get("db") and r.get("run_id")]
                entry = {"db": str(Path(db_path).resolve()), "run_id": str(run_id)}
                recs = [r for r in recs if not (r["db"] == entry["db"] and r["run_id"] == entry["run_id"])]
                recs.append(entry)
                recs = recs[-32:]
                tmp = idx_p.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                tmp.write_bytes(strict_json_dumps(recs).encode("utf-8"))
                os.replace(tmp, idx_p)
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def query_passive_negative_lessons(
    station_home: Path | str | None = None, *, method_ids: tuple[str, ...] = (), query: str = "",
    exclude_db: Path | str | None = None, max_bytes: int = 600, max_projects: int = 16,
) -> list[dict[str, Any]]:
    """Passive, bounded cross-project R15 negative-boundary recall (<=600 B, live-verified refs, excludes infra errors)."""
    if os.environ.get("GX_PASSIVE_LESSONS") == "0":
        return []
    mdir = station_memory_dir(station_home)
    if mdir is None or not mdir.is_dir():
        return []
    from .evidence import fold_with_provenance
    excl = str(Path(exclude_db).resolve()) if exclude_db else None
    refs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    proj_p = mdir / "projects.json"
    if proj_p.is_file():
        try:
            for r in strict_json_loads(proj_p.read_bytes()):
                if isinstance(r, dict) and r.get("db") and r.get("run_id"):
                    pair = (str(Path(str(r["db"])).resolve()), str(r["run_id"]))
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        refs.append(pair)
        except Exception:
            pass
    tokens = {
        t for src in (*method_ids, query) for t in re.findall(r"[a-z0-9]{3,}", str(src or "").lower())
        if t not in ("method", "model", "script", "data", "run", "test", "file", "json", "csv", "txt", "out")
    }
    if not tokens:
        return []
    out: list[dict[str, Any]] = []
    used_b = 2
    scanned = 0
    for db_s, rid in reversed(refs):
        if excl and db_s == excl:
            continue
        if scanned >= max_projects:
            break
        db_p = Path(db_s)
        if not db_p.is_file() or not (db_p.parent / "objects" / "blobs").is_dir():
            continue
        scanned += 1
        ro: sqlite3.Connection | None = None
        try:
            ro = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=0.5)
            ro.row_factory = sqlite3.Row
            st_ro = Store(db_p, ro)
            ar_ro = ArtifactStore(st_ro, db_p.parent / "objects")
            board = fold_with_provenance(st_ro, ar_ro, rid)
            for iss_d in (board.get("issues") or {}).values():
                for hid, hd in (iss_d.get("hypotheses") or {}).items():
                    if hd.get("status") not in ("DEAD_END", "FALSIFIED") or hd.get("reopened_by_retraction"):
                        continue
                    fkind = str(hd.get("failure_kind") or "scientific_negative").strip().lower()
                    if fkind in _INFRA_FAILURE_KINDS:
                        continue
                    valid_ltxt = ""
                    for l_ent in reversed(hd.get("lessons") or ()):
                        if not isinstance(l_ent, Mapping):
                            continue
                        l_refs = [str(x) for x in (l_ent.get("refs") or ()) if str(x).strip()]
                        # Require explicit R15-verified evidence refs so ungrounded prose never propagates cross-project!
                        if not l_refs:
                            continue
                        st_l, _, _ = resolve_validity(st_ro, ar_ro, [rid], [{"origin_run": rid, "ref": lr} for lr in l_refs])
                        if st_l != "VALID":
                            continue
                        cand_t = str(l_ent.get("text") or "").strip()
                        if cand_t and not _INFRA_TEXT_RE.search(cand_t):
                            valid_ltxt = cand_t
                            break
                    if not valid_ltxt:
                        continue
                    # Require direct token overlap with this specific hypothesis/lesson (never leak unrelated run lessons!)
                    l_toks = set(re.findall(r"[a-z0-9]{3,}", f"{hid} {valid_ltxt}".lower()))
                    if not (tokens & l_toks):
                        continue
                    item = {"run_id": rid, "hypothesis_id": str(hid), "status": str(hd["status"]), "lesson": valid_ltxt[:140]}
                    ib = len(strict_json_dumps(item).encode("utf-8")) + 2
                    if used_b + ib > max_bytes:
                        return out
                    out.append(item)
                    used_b += ib
        except Exception:
            continue
        finally:
            if ro is not None:
                ro.close()
    return out
