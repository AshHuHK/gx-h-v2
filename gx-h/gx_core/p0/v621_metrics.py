"""Extract and cite numerical findings from a named, sealed Job output."""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation, localcontext
import json
import math
import re

from ..artifacts import ArtifactService
from ..artifacts.tabular import TableFormat, parsed_content_type, table_view
from ..domain import ids
from ..errors import GxError, SchemaInvalid, ScopeDenied
from . import manifest
from .v62_evidence import _fact

SCHEMA = "gx.verified_metric/1"
MISSING = "gx.metric_unavailable/1"
REPORT_SCHEMA = "gx.v622.module_report_bundle.1"
OPERANDS = {"integer/1": ("pointer",), "decimal/1": ("pointer",),
            "ratio/1": ("numerator", "denominator"), "difference/1": ("left", "right")}
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
TAG = re.compile(r"\{\{metric:([^{}]+)\}\}")
ROW_CITATION = re.compile(r"(?<![a-zA-Z0-9_])(?P<source>gxa_[a-zA-Z0-9_-]+)#(?P<key>[a-zA-Z0-9_-]+)")
JSON_LOCATOR = re.compile(r"(?<![A-Za-z0-9_/])(?:/[A-Za-z0-9_~-]+){2,}")
NUMBER = re.compile(r"(?<![a-zA-Z_\d])[+−-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?")
# File names, accessions, calendar years, entity refs and structural/workflow labels are not scientific measurements.
IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[a-zA-Z0-9_.-]+\.(?:cif|pdb|csv|json|jsonl|txt|pdf|xml|yaml|yml|fasta|fa|tsv|md|py|sh|log|ckpt|pt|sdf|mol2)|"
    r"[0-9][A-Z][A-Z0-9]{2}|"
    r"(?:arXiv:)?[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}(?:v[1-9][0-9]*)?|"
    r"[0-9]+(?:\.[0-9]+){2,}"
    r")(?![A-Za-z0-9_]|\.\d)"
)
# Non-metric software, schema, entity, workflow-stage and structural-locator identifiers.
# Never exempt bare scientific measurements, ratios (e.g. 149/164), decimal quantities, or bare ranges (e.g. 101-120).
_METRIC_WORD_PREFIXES = frozenset({
    "delta", "minus", "negative", "rmsd", "plddt", "iptm", "ptm", "ipae", "pae", "pde",
    "clearance", "distance", "dist", "bond", "length", "score", "energy", "ddg", "dg",
    "kd", "ki", "ic50", "ec50", "ld50", "gi50", "ki50", "ac50", "cc50", "mic", "mbc",
    "tm", "ph", "temp", "temperature", "error", "bias",
    "ratio", "count", "hits", "hit", "coverage", "loss", "sasa", "area", "angle",
    "value", "metric", "threshold", "limit", "min", "max", "mean", "median", "std",
    "variance", "rate", "fraction", "percent", "pct", "yield", "mass", "weight",
    "affinity", "activity", "potency", "resolution", "clash", "clashes", "strain",
    "gap", "offset", "depth", "width", "height", "radius", "volume", "charge",
})
# Chain-prefixed residue locators / ranges: A:160, A:285-290, B:1-11.
# Validated against bound structural context (mmCIF/PDB/TargetSpec/CandidateCohort) when available.
CHAIN_RESIDUE_LOCATOR = re.compile(
    r"(?<![A-Za-z0-9_])(?P<chain>[A-Z]):(?P<start>[0-9]{1,5})(?:[-–](?P<end>[0-9]{1,5}))?(?!\.\d)(?![A-Za-z0-9_])"
)
NON_METRIC_ID_PATTERNS = (
    # Versioned GX contracts/schemas: gx.target_spec/2, gx.candidate_cohort/2, gx.v62.module_report_bundle.1
    re.compile(r"(?<![A-Za-z0-9_-])gx\.[a-z][a-z0-9_.-]*/[0-9]+(?:\.[0-9]+)*(?!\.\d)(?![A-Za-z0-9_-])"),
    # GX internal entity references: gxa_..., gxj_..., gxr_..., gxt_..., gxb_..., module_..., branch_..., metric_...
    re.compile(r"(?<![A-Za-z0-9_])(?:gx[ajrtbcspl]|gxcx|gxsb|gxq|rsv|module|branch|node|metric|claim|eval|stg)_[A-Za-z0-9_-]{3,}(?![A-Za-z0-9_])"),
    # UUIDs (e.g. thread / turn / lease / message IDs)
    re.compile(r"(?<![A-Za-z0-9_-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![A-Za-z0-9_-])"),
    # ISO-8601 dates and timestamps (e.g. 2026-11-30, 2026-11-30T01:29:38.630Z)
    re.compile(r"(?<![A-Za-z0-9_-])(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?(?!\.\d)(?![A-Za-z0-9_-])"),
    # SHA-256 / hex digests (>=12 hex chars containing at least one letter a-f so pure decimal ints are never matched)
    re.compile(r"(?<![A-Za-z0-9_])(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*[0-9])[0-9a-fA-F]{12,64}(?![A-Za-z0-9_])"),
    # UniProt accessions (6-char or 10-char standard format, e.g. A0A0K8P6T7, P12345)
    re.compile(r"(?<![A-Za-z0-9_])(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9][A-Z][A-Z0-9]{2}[0-9](?:[A-Z][A-Z0-9]{2}[0-9])?)(?![A-Za-z0-9_])"),
    # 3-letter amino-acid residue tags (strictly the 20 standard amino acids): SER160, ASP206, HIS237, Ser-160, ARG_285
    re.compile(r"(?<![A-Za-z0-9_])(?:ALA|ARG|ASN|ASP|CYS|GLN|GLU|GLY|HIS|ILE|LEU|LYS|MET|PHE|PRO|SER|THR|TRP|TYR|VAL|Ala|Arg|Asn|Asp|Cys|Gln|Glu|Gly|His|Ile|Leu|Lys|Met|Phe|Pro|Ser|Thr|Trp|Tyr|Val)[-_]?[0-9]{1,5}(?!\.\d)(?![A-Za-z0-9_])"),
    # 1-letter residue range / mutation-site pairs: R285-S290, S160A (must have non-digit letter anchor, never matches 2E19)
    re.compile(r"(?<![A-Za-z0-9_])[ACDEFGHIKLMNPQRSTVWY][0-9]{1,4}(?:[-–][ACDEFGHIKLMNPQRSTVWY][0-9]{1,4}|[ACDEFGHIKLMNPQRSTVWY])(?!\.\d)(?![A-Za-z0-9_])"),
    # Named workflow / rubric / document stage & label references: Stage 1, Stage-2, Gate 11, Round 1, Attempt 3, Repair 2, Model 0
    re.compile(r"\b(?:Stage|Phase|Step|Gate|Round|Attempt|Tier|Track|Pass|Batch|Rep|Replicate|Model|Rank|Cluster|Repair|Level|Mode|Version|Ver|Rev|Revision|Section|Table|Figure|Fig|Appendix|Part|Panel|Rule|Check|Criterion|Task|Job|Run|Seed|Trial|Split|Fold|Epoch|Layer|Head|Block|Prompt|Turn)\s*[-#]?\s*[0-9]{1,4}[A-Za-z]?(?!\.\d)\b", re.I),
    # Semantic / software version tokens: v2, v1.1.0, k3.1-pro, gpt-6.2-astra, Boltz-2, BoltzGen-1, RFdiffusion-3, AlphaFold-3, ESM-3, ESMFold-2
    re.compile(r"(?<![A-Za-z0-9_-])(?:v[0-9]+(?:\.[0-9]+){0,2}|(?:k[0-9]+(?:\.[0-9]+)+|gpt-[0-9]+(?:\.[0-9]+)+)(?:-[a-zA-Z0-9]+)*|(?:Boltz|BoltzGen|RFdiffusion|AlphaFold|ESMFold|ESM|OmegaFold|RoseTTAFold|ColabFold|ProteinMPNN|LigandMPNN|OpenFold|Chai|Protenix|GX|Codex)[-_]?[0-9]+(?:\.[0-9]+)?)(?!\.\d)(?![A-Za-z0-9_@-])", re.I),
)
# Hyphenated or underscored integer entity/candidate IDs (e.g. boltzgen-001, boltz2-000, cand_001, design-01, record-2, r2-v3).
# Checked via callback to refuse metric-word prefixes (e.g. rmsd-2, delta-3, ld50-20, ec50_5), @version strings, and unit-followed quantities.
HYPHEN_OR_UNDERSCORE_ID = re.compile(
    r"(?<![A-Za-z0-9_@-])(?P<prefix>[A-Za-z][A-Za-z0-9]*)(?P<rest>(?:[-_](?:[A-Za-z][A-Za-z0-9]*|[0-9]{1,6}))+)(?!\.\d)(?![A-Za-z0-9_@-])"
)
_UNIT_AFTER_ID = re.compile(
    r"\s*(?:(?:Å|angstrom|angstroms|nm|pm|mV|kV|mA|kJ|kcal|mol|nM|uM|µM|mM|pM|fM|ms|min|hr|hrs|deg|kDa|Da|ppm|ppb|mg|ug|µg|ng|kg|mL|uL|µL|folds?)\b|[%°倍])",
    re.I,
)
# Metric-word tokens containing embedded digits (e.g. IC50, EC50, LD50, GI50, KI50, AC50, CC50, KD50)
# and metric-word prefixes attached to numeric literals via _, -, :, =, or whitespace (e.g. EC50_5, KD_5, KD=0.5, IC50-10, rmsd_2).
_EMBEDDED_DIGIT_METRIC_WORDS = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:ic|ec|ld|gi|ki|ac|cc|ed|td)50|(?:kd|ki|ic|ec|ld)\d+)(?![A-Za-z0-9])",
    re.I,
)
_METRIC_PREFIX_NUMBER = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join(sorted(_METRIC_WORD_PREFIXES, key=len, reverse=True))
    + r")(?:[-_:=]\s*|\s+)[+−-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?",
    re.I,
)
CALENDAR_YEAR = re.compile(r"\b(?:from|in|published|released|deposited|year)\s+(?:19|20)\d{2}\b"
                           r"(?=\s*(?:[,.;:)](?!\d)|$|and\b|with\b|by\b))", re.I)
METRIC_READER_BYTES = 2_000_000


def definition_errors(specs):
    if not isinstance(specs, dict) or not 1 <= len(specs) <= 32:
        return ["metric_specs must name between one and 32 metrics"]
    errors = []
    for name, spec in specs.items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(spec, dict):
            errors.append("Invalid metric name or declaration")
            continue
        operands = OPERANDS.get(spec.get("op")) if isinstance(spec.get("op"), str) else None
        reader = spec.get("reader")
        if (not operands or reader not in ("json/1", "csv-row/1") or
                not isinstance(spec.get("unit"), str) or not spec["unit"].strip() or
                type(spec.get("places")) is not int or not 0 <= spec["places"] <= 12):
            errors.append(f"{name}: unsupported formula, reader, unit or display precision")
            continue
        fields = {"op", "reader", "unit", "places", "scope", "bounds", "source_unit", "scale", "result_pointer", *operands}
        scope = spec.get("scope", {})
        result_pointer = spec.get("result_pointer")
        if "result_pointer" in spec and (not isinstance(result_pointer, str) or not result_pointer.startswith("/")):
            errors.append(f"{name}: invalid result field selector")
            continue
        if (spec.keys() - fields or not isinstance(scope, dict) or
                any(not isinstance(k, str) or not NAME.fullmatch(k) for k in scope) or
                any(not isinstance(p, str) or not p.startswith("/") for p in
                    [*(spec.get(k) for k in operands), *scope.values()])):
            errors.append(f"{name}: invalid operand or scope selector")
            continue
        try:
            if ("scale" in spec or "source_unit" in spec) and (
                    not isinstance(spec.get("source_unit"), str) or not spec["source_unit"] or
                    _number(spec.get("scale")) <= 0 or spec["op"] not in ("decimal/1", "difference/1")):
                raise ValueError()
            if "bounds" in spec:
                lo, hi = spec["bounds"]
                if not isinstance(spec["bounds"], list) or _number(lo) > _number(hi):
                    raise ValueError()
            if spec["op"] == "integer/1" and spec["places"] != 0:
                raise ValueError()
        except (ValueError, TypeError):
            errors.append(f"{name}: invalid scale, bounds or count precision")
    return errors


def _number(v):
    if type(v) not in (int, float, Decimal):
        raise ValueError("expected a numeric observation")
    n = Decimal(str(v))
    if not n.is_finite() or abs(n.adjusted()) > 308 or len(n.as_tuple().digits) > 1024:
        raise ValueError("nonfinite or unsupported numeric observation")
    return n


def _read(raw, reader, name, media, *, assets=None, verified_sha=None):
    media_name = parsed_content_type(media).get_content_type()
    generic = media_name in ("application/octet-stream", "text/plain")
    if reader == "json/1" and (media_name == "application/json" or media_name.endswith("+json") or generic and name.endswith(".json")):
        return json.loads(raw, parse_float=Decimal)
    fmt = TableFormat.for_artifact(media, name)
    if reader == "csv-row/1" and fmt and fmt.dialect == "excel":
        record = table_view(raw, fmt, verified_sha=verified_sha, cache=assets.table_cache() if assets else None).named_record()
        def cell(v):
            if re.fullmatch(r"[+-]?\d+", v):
                return int(v)
            try:
                return Decimal(v)
            except InvalidOperation:
                return v
        return {k: cell(v) for k, v in record.items()}
    raise ValueError("no compatible metric reader for the output format")


def _json_number(value):
    if value == value.to_integral_value():
        return int(value)
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("numeric observation exceeds the supported range")
    return number


def _scope_value(value):
    if isinstance(value, list):
        return [_scope_value(v) for v in value]
    if type(value) in (Decimal, int, float):
        return _json_number(_number(value))
    if type(value) in (str, bool):
        return value
    raise ValueError("selection scope must be a finite scalar or list")


def calculate(spec, document):
    """The only rounding here is the final displayed representation."""
    operands = {k: _fact(document, spec[k]) for k in OPERANDS[spec["op"]]}
    scope = {k: _scope_value(_fact(document, p)) for k, p in spec.get("scope", {}).items()}
    with localcontext() as ctx:
        ctx.prec = 50
        values = {k: _number(v) for k, v in operands.items()}
        if spec["op"] == "ratio/1":
            n, d = operands["numerator"], operands["denominator"]
            if type(n) is not int or type(d) is not int or n < 0 or d <= 0:
                raise ValueError("count ratio needs exact nonnegative count and positive denominator")
            raw = values["numerator"] / values["denominator"]
        elif spec["op"] == "difference/1":
            raw = values["left"] - values["right"]
        else:
            if spec["op"] == "integer/1" and (type(operands["pointer"]) is not int or operands["pointer"] < 0):
                raise ValueError("integer measurement requires an integer field")
            raw = values["pointer"]
        raw *= _number(spec.get("scale", 1))
        if "bounds" in spec and not (_number(spec["bounds"][0]) <= raw <= _number(spec["bounds"][1])):
            raise ValueError("measurement outside declared bounds")
        display = format(raw, f".{spec['places']}f")
        if spec["op"] == "ratio/1":
            display = f"{n}/{d} ({display})"
        elif spec["unit"] != "1":
            display += " " + spec["unit"]
        return dict(op=spec["op"], reader=spec["reader"], unit=spec["unit"], places=spec["places"],
                    selectors={k: spec[k] for k in operands}, scope=scope, value=_json_number(raw),
                    raw_value=str(raw), display=display,
                    **{k: _json_number(v) for k, v in values.items() if k != "pointer"})


def from_output(conn, rid, ref, *, evidence_summary=None):
    """Called only after the owning scope has admitted this ref for reading."""
    from . import v62_outputs
    assets = ArtifactService(conn)
    meta = assets.describe(ref)
    if meta["run_id"] != rid:
        raise ScopeDenied("Metric outside the presented Run")
    if meta["origin"] != "JOB_OUTPUT" or not meta["job_id"]:
        return []
    job_id = meta["job_id"]
    sealed = manifest.read_manifest(conn, job_id, missing_ok=True)
    if not sealed or not sealed["completion"] or sealed["completion"]["status"] != "SUCCEEDED":
        return []
    adm = sealed["admission"]
    output = next((o for o in sealed["completion"]["outputs"] if o["artifact_ref"] == ref), None)
    if not output:
        return []
    name = output["output_name"]
    decl = next((d for d in adm.get("output_declarations", []) if d["name"] == name), {})
    specs = decl.get("metric_specs")
    if not specs and (evidence_summary is None or not decl or "declaration_name" not in output
                      or meta["bytes"] > 32_768 or not name.endswith(".json")):
        return []
    if adm["run_id"] != rid or meta["sha256"] != output["sha256"]:
        raise SchemaInvalid("Metric publication differs from original named output")
    binding = v62_outputs._binding(adm, output)
    if (output.get("runner_sha256", output["sha256"]) != output["sha256"] or
            any(output.get(k) != v for k, v in binding.items())):
        raise SchemaInvalid("Metric publication differs from admitted output binding")
    if not specs:
        # Small optional job reports need no numerical endpoint declaration. Large reports use
        # the JSON already opened by a declared reader, without a separate artifact scan.
        from . import evidence_statistics
        try:
            doc = json.loads(assets.read_bytes(ref, expected_sha256=output["sha256"], max_bytes=32_768))
        except (GxError, UnicodeError, ValueError):
            return []
        evidence_summary.extend(evidence_statistics.project(doc, ref))
        return []
    unassessed = {}
    if sealed["completion"].get("sci_verification_receipt"):
        row = conn.execute("SELECT summary_json FROM p0_sci_verification_receipts WHERE run_id=? AND job_id=?",
                           (rid, job_id)).fetchone()
        if row:
            unassessed = json.loads(row[0]).get("unassessed_measurements", {}).get(output["sha256"], {})
    proof = dict(artifact_ref=ref, sha256=meta["sha256"], job_id=job_id, output_name=name,
                 method=adm["capability"], admission_sha256=sealed["admission_hash"],
                 manifest_sha256=sealed["manifest_hash"], provenance_cursor=adm.get("provenance_cursor"),
                 inputs=binding["source_inputs"])
    readers = {}
    metrics = []
    for key, spec in specs.items():
        item = dict(metric_id=key, **proof)
        try:
            reader = spec["reader"]
            if reader not in readers:
                readers[reader] = _read(assets.read_bytes(ref, max_bytes=METRIC_READER_BYTES,
                                                       expected_sha256=output["sha256"]), reader, name, meta["media_type"],
                                        assets=assets, verified_sha=output["sha256"])
            if reason := unassessed.get(spec.get("pointer")):
                raise ValueError(reason)
            fields = calculate(spec, readers[reader])
            if any(k in adm["parameters"] and adm["parameters"][k] != v for k, v in fields["scope"].items()):
                raise ValueError("output scope differs from admitted method parameters")
            if "input_sha256" in fields["scope"] and fields["scope"]["input_sha256"] not in {
                    p["sha256"] for p in proof["inputs"]}:
                raise ValueError("output identifies another scientific input")
            item.update(schema=SCHEMA, **fields)
        except (GxError, ValueError, ArithmeticError, KeyError, IndexError, TypeError, UnicodeError, csv.Error) as exc:
            item.update(schema=MISSING, reason=str(exc), reader=spec["reader"])
        item["metric_ref"] = "metric_" + ids.sha256_of_obj(item)
        metrics.append(item)
    if evidence_summary is not None and "json/1" in readers:
        from . import evidence_statistics
        evidence_summary.extend(evidence_statistics.project(readers["json/1"], ref))
    return metrics


def _cited(conn, rid, refs, cache=None, *, evidence_summary=None):
    assets = ArtifactService(conn)
    found = {}
    cache = {} if cache is None else cache
    for ref in dict.fromkeys(refs):
        if ref in cache:
            found.update(cache[ref])
            continue
        # Goal evidence can also cite source-event and prior decision identities.
        row = conn.execute("SELECT kind,run_id FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
        if row is None:
            continue
        if row["run_id"] != rid:
            raise ScopeDenied("Metric source belongs to another Run")
        if row["kind"] == "module_report_bundle":
            record = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                                  (rid, ref)).fetchone()
            if not record:
                continue
            receipt = json.loads(record[0])
            raw = assets.read_bytes(ref, expected_sha256=receipt["report_sha256"])
            doc = json.loads(raw)
            if evidence_summary is not None:
                from . import evidence_statistics
                evidence_summary.extend(evidence_statistics.project(doc, ref))
            entries = doc.get("verified_metrics", []) if doc.get("schema") in (REPORT_SCHEMA, "gx.v623.module_report_bundle.1") else doc.get("metrics", [])
        else:
            entries = from_output(conn, rid, ref, evidence_summary=evidence_summary)
        cache[ref] = {e["metric_ref"]: e for e in entries}
        found.update(cache[ref])
    return list(found.values())


def _method_identifiers(conn, rid):
    from .v62_catalog import _inputs
    inputs = _inputs(conn, rid)
    rcat = inputs.get("research_catalog") or {}
    cards = [*inputs.get("capability_catalog", ()), *rcat.get("public_methods", ())]
    found = {m["capability_version"] for m in cards if isinstance(m, dict) and m.get("capability_version")}
    for sk in rcat.get("knowledge_skills", ()):
        if isinstance(sk, dict):
            if sk.get("skill_version"):
                found.add(sk["skill_version"])
            if sk.get("skill_id") and sk.get("version"):
                found.add(f"{sk['skill_id']}@{sk['version']}")
    # Include dynamically selected Goal capabilities, module grants, registered capabilities, and installed plugins
    # so genuine bound/installed @ver identifiers are exempted while fake versions (e.g. @99) remain strictly rejected.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "v6_goals" in tables:
        row = conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        if row and row[0]:
            try:
                caps = json.loads(row[0])
                if isinstance(caps, dict):
                    found.update(k for k in caps if isinstance(k, str) and "@" in k)
            except Exception:
                pass
    if "v62_modules" in tables:
        for row in conn.execute("SELECT grant_json FROM v62_modules WHERE run_id=?", (rid,)):
            try:
                grant = json.loads(row[0]) if row[0] else {}
                for cap in grant.get("capabilities", ()) if isinstance(grant, dict) else ():
                    if isinstance(cap, str) and "@" in cap:
                        found.add(cap)
            except Exception:
                pass
    if "capabilities" in tables:
        for row in conn.execute("SELECT capability_id, version FROM capabilities"):
            if row[0] and row[1] is not None:
                found.add(f"{row[0]}@{row[1]}")
    if "plugin_versions" in tables:
        for row in conn.execute("SELECT plugin_id, version FROM plugin_versions"):
            if row[0] and row[1]:
                found.add(f"{row[0]}@{row[1]}")
    return found


_NON_ID_STOPWORDS = _METRIC_WORD_PREFIXES | frozenset({
    "in", "on", "at", "to", "by", "of", "for", "from", "is", "are", "was", "were", "be",
    "has", "have", "had", "with", "without", "as", "than", "above", "below", "over",
    "under", "near", "around", "about", "approx", "plus", "per", "up", "down", "out",
    "off", "into", "onto", "only", "just", "not", "no", "non", "zero", "one", "two",
    "all", "any", "each", "every", "between", "within", "across", "among", "least",
    "most", "more", "less", "equals", "equal", "eq", "gt", "lt", "ge", "le", "observed",
    "measured", "apparent", "reported", "expected", "predicted", "calculated", "computed",
    "true", "false", "total", "net", "raw", "final", "initial",
})


def _chain_entry(chains, chain_id):
    ch = str(chain_id).strip().upper()
    if not ch or len(ch) > 4:
        return None
    return chains.setdefault(ch, {"residues": set(), "ranges": []})


def _add_chain_residue(chains, chain_id, res_num):
    entry = _chain_entry(chains, chain_id)
    if entry is None:
        return
    try:
        val = int(res_num)
    except (TypeError, ValueError):
        return
    if val >= 0:
        entry["residues"].add(val)


def _add_chain_range(chains, chain_id, lo, hi):
    entry = _chain_entry(chains, chain_id)
    if entry is None:
        return
    try:
        a, b = int(lo), int(hi)
    except (TypeError, ValueError):
        return
    if a <= b and b >= 0:
        entry["ranges"].append((a, b))


def _ingest_residue_spec(chains, item, default_chain=None):
    if isinstance(item, str):
        for m in CHAIN_RESIDUE_LOCATOR.finditer(item):
            ch = m.group("chain")
            start = int(m.group("start"))
            if m.group("end"):
                _add_chain_range(chains, ch, start, int(m.group("end")))
            else:
                _add_chain_residue(chains, ch, start)
        return
    if isinstance(item, dict):
        ch = (
            item.get("chain")
            or item.get("auth_asym_id")
            or item.get("label_asym_id")
            or item.get("chain_id")
            or default_chain
        )
        if ch:
            for key in ("auth_seq_id", "label_seq_id", "uniprot_seq_id", "resseq", "residue_number", "seq_id", "position"):
                if item.get(key) is not None:
                    _add_chain_residue(chains, ch, item[key])
            for lo_k, hi_k in (
                ("min_auth_seq_id", "max_auth_seq_id"),
                ("min_label_seq_id", "max_label_seq_id"),
                ("min_seq_id", "max_seq_id"),
                ("start", "end"),
                ("min", "max"),
            ):
                if item.get(lo_k) is not None and item.get(hi_k) is not None:
                    _add_chain_range(chains, ch, item[lo_k], item[hi_k])
            for rkey in ("auth_range", "label_range", "residue_range", "range"):
                rng = item.get(rkey)
                if isinstance(rng, (list, tuple)) and len(rng) == 2:
                    _add_chain_range(chains, ch, rng[0], rng[1])
                elif isinstance(rng, dict) and rng.get("min") is not None and rng.get("max") is not None:
                    _add_chain_range(chains, ch, rng["min"], rng["max"])
            for subkey in ("residues", "positions", "mapping", "map"):
                sub = item.get(subkey)
                if isinstance(sub, list):
                    for s in sub:
                        _ingest_residue_spec(chains, s, default_chain=ch)
                elif isinstance(sub, dict):
                    for k, v in sub.items():
                        _add_chain_residue(chains, ch, k)
                        _add_chain_residue(chains, ch, v)


def _extract_chains_from_json_doc(doc):
    if not isinstance(doc, dict):
        return None
    schema_name = str(doc.get("schema") or doc.get("schema_version") or "").strip().lower()
    is_struct_json = (
        schema_name.startswith("gx.target_spec/")
        or schema_name.startswith("gx.candidate_cohort/")
        or schema_name.startswith("gx.macrocycle.")
        or "hotspot_residues" in doc
        or "forbidden_residues" in doc
    )
    if not is_struct_json:
        return None
    chains = {}
    for ent in doc.get("entities") or ():
        if not isinstance(ent, dict):
            continue
        ch_ids = [ent.get(k) for k in ("chain", "label_asym_id", "auth_asym_id") if ent.get(k)]
        seq = ent.get("sequence")
        for ch in dict.fromkeys(ch_ids):
            _chain_entry(chains, ch)
            if isinstance(seq, str) and seq.strip():
                _add_chain_range(chains, ch, 1, len(seq.strip()))
            _ingest_residue_spec(chains, ent, default_chain=ch)
    numbering = doc.get("numbering")
    if isinstance(numbering, list):
        for entry in numbering:
            _ingest_residue_spec(chains, entry)
    elif isinstance(numbering, dict):
        _ingest_residue_spec(chains, numbering)
        for v in numbering.values():
            if isinstance(v, (dict, list)):
                for item in (v if isinstance(v, list) else [v]):
                    _ingest_residue_spec(chains, item)
    for key in ("hotspot_residues", "forbidden_residues", "target_residues", "binding_site_residues", "residues"):
        vals = doc.get(key)
        if isinstance(vals, list):
            for item in vals:
                _ingest_residue_spec(chains, item)
    for cand in doc.get("candidates") or ():
        if not isinstance(cand, dict):
            continue
        b_ch = cand.get("binder_chain")
        b_seq = cand.get("sequence") or cand.get("binder_sequence")
        if b_ch and isinstance(b_seq, str) and b_seq.strip():
            _add_chain_range(chains, b_ch, 1, len(b_seq.strip()))
        elif b_ch:
            _chain_entry(chains, b_ch)
        t_ch = cand.get("target_chain")
        t_seq = cand.get("target_sequence")
        if t_ch and isinstance(t_seq, str) and t_seq.strip():
            _add_chain_range(chains, t_ch, 1, len(t_seq.strip()))
        for ckey in ("hotspot_contacts", "forbidden_contacts", "residues"):
            cvals = cand.get(ckey)
            if isinstance(cvals, list):
                for item in cvals:
                    _ingest_residue_spec(chains, item)
    # Finalize min..max bounds for chains that recorded multiple explicit residues if no explicit range exists.
    return chains or None


def _extract_chains_from_mmcif(text):
    chains = {}
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        if lines[i].strip() == "loop_":
            i += 1
            cols = []
            while i < n and lines[i].lstrip().startswith("_"):
                cols.append(lines[i].strip().split()[0])
                i += 1
            if cols and any(c.startswith("_atom_site.") for c in cols):
                idx_group = cols.index("_atom_site.group_PDB") if "_atom_site.group_PDB" in cols else None
                pairs = []
                if "_atom_site.auth_asym_id" in cols and "_atom_site.auth_seq_id" in cols:
                    pairs.append((cols.index("_atom_site.auth_asym_id"), cols.index("_atom_site.auth_seq_id")))
                if "_atom_site.label_asym_id" in cols and "_atom_site.label_seq_id" in cols:
                    pairs.append((cols.index("_atom_site.label_asym_id"), cols.index("_atom_site.label_seq_id")))
                max_idx = max([idx_group or 0, *(max(a, b) for a, b in pairs)]) if pairs else 0
                while i < n:
                    s = lines[i].strip()
                    if not s or s.startswith("#") or s == "loop_" or s.startswith("_") or s.startswith("data_"):
                        break
                    toks = s.split()
                    if len(toks) > max_idx and (idx_group is None or toks[idx_group] in ("ATOM", "HETATM")):
                        for ch_i, res_i in pairs:
                            ch = toks[ch_i]
                            res = toks[res_i]
                            if ch not in (".", "?") and res not in (".", "?"):
                                _add_chain_residue(chains, ch, res)
                    i += 1
                continue
        i += 1
    for info in chains.values():
        if info["residues"]:
            info["ranges"].append((min(info["residues"]), max(info["residues"])))
    return chains or None


def _extract_chains_from_pdb(text):
    chains = {}
    for line in text.splitlines():
        if len(line) >= 26 and line[:6] in ("ATOM  ", "HETATM"):
            ch = line[21].strip()
            res = line[22:26].strip()
            if ch and res:
                _add_chain_residue(chains, ch, res)
    for info in chains.values():
        if info["residues"]:
            info["ranges"].append((min(info["residues"]), max(info["residues"])))
    return chains or None


def _build_structural_context(conn, rid, refs, cache=None):
    """Inspect bound structural artifacts (TargetSpec, CandidateCohort, mmCIF, PDB) to collect valid chains/residues."""
    if conn is None or not refs:
        return None
    cache = {} if cache is None else cache
    assets = ArtifactService(conn)
    merged = {}
    for ref in dict.fromkeys(r for r in refs if isinstance(r, str) and r):
        if ref not in cache:
            parsed = None
            row = conn.execute(
                "SELECT kind, schema_ref, media_type, rel_path, bytes FROM artifacts WHERE artifact_ref=? AND run_id=?",
                (ref, rid),
            ).fetchone()
            if row is not None and (row["bytes"] or 0) <= METRIC_READER_BYTES:
                media = parsed_content_type(row["media_type"]).get_content_type()
                rel = (row["rel_path"] or "").lower()
                kind = (row["kind"] or "").lower()
                is_json = media == "application/json" or media.endswith("+json") or rel.endswith(".json")
                is_cif = "cif" in media or rel.endswith((".cif", ".mmcif")) or "mmcif" in kind
                is_pdb = "pdb" in media or rel.endswith(".pdb") or kind == "pdb"
                try:
                    if is_json and (row["bytes"] or 0) <= 262_144:
                        doc = assets.read_json(ref)
                        parsed = _extract_chains_from_json_doc(doc)
                    elif is_cif:
                        raw = assets.read_bytes(ref, max_bytes=METRIC_READER_BYTES).decode("utf-8", errors="ignore")
                        parsed = _extract_chains_from_mmcif(raw)
                    elif is_pdb:
                        raw = assets.read_bytes(ref, max_bytes=METRIC_READER_BYTES).decode("utf-8", errors="ignore")
                        parsed = _extract_chains_from_pdb(raw)
                except Exception:
                    parsed = None
            cache[ref] = parsed
        art_chains = cache[ref]
        if not art_chains:
            continue
        for ch, info in art_chains.items():
            dst = merged.setdefault(ch, {"residues": set(), "ranges": []})
            dst["residues"].update(info["residues"])
            dst["ranges"].extend(info["ranges"])
    return {"chains": merged} if merged else None


def _chain_locator_valid(structural_context, chain, start, end):
    chains = structural_context.get("chains") if isinstance(structural_context, dict) else None
    if not chains:
        return True
    info = chains.get(chain)
    if info is None:
        return False
    if end < start:
        return False

    def _ok(pos):
        if pos in info["residues"]:
            return True
        return any(lo <= pos <= hi for lo, hi in info["ranges"])

    return _ok(start) and _ok(end)


def _strip_non_metric_identifiers(text, *, structural_context=None):
    """Remove strictly non-metric identifiers (IDs, versions, stages, validated residue locators) without relaxing numeric measurements."""
    prose = text
    for pattern in NON_METRIC_ID_PATTERNS:
        prose = pattern.sub(" ", prose)

    def _chain_locator(match):
        chain = match.group("chain")
        start = int(match.group("start"))
        end = int(match.group("end")) if match.group("end") else start
        if structural_context and not _chain_locator_valid(structural_context, chain, start, end):
            return match.group(0)
        return " "

    prose = CHAIN_RESIDUE_LOCATOR.sub(_chain_locator, prose)

    def _hyphen_or_underscore_id(match):
        token = match.group(0)
        if not any(ch.isdigit() for ch in token):
            return token
        prefix = match.group("prefix").lower()
        if prefix in _NON_ID_STOPWORDS:
            return token
        if _UNIT_AFTER_ID.match(prose, match.end()):
            return token
        # Reject if any non-numeric segment is a metric word (e.g. my-rmsd-2, binder-plddt-56, ld50-20, ec50_5)
        segments = re.split(r"[-_]", token)
        if any(seg.lower() in _METRIC_WORD_PREFIXES for seg in segments if seg and not seg.isdigit()):
            return token
        return " "

    prose = HYPHEN_OR_UNDERSCORE_ID.sub(_hyphen_or_underscore_id, prose)
    return prose


def _quantity_context(text, match):
    start = match.start()
    while start and text[start - 1].isspace():
        start -= 1
    return (start > 0 and text[start - 1] in "=<>≤≥") or _UNIT_AFTER_ID.match(text, match.end())


def _render(text, metrics, methods=(), *, protected=(), used=None, field=None, structural_context=None):
    if isinstance(text, list):
        return [_render(part, metrics, methods, used=used, structural_context=structural_context) for part in text]
    if not isinstance(text, str):
        raise SchemaInvalid("Quantitative interpretation must be text")
    checked = text
    for start, end in protected:
        checked = checked[:start] + " " * (end - start) + checked[end:]
    without_tags = TAG.sub("", checked)
    prose = without_tags
    if "@" in prose:
        prose = re.sub(r"(?<![\w.-])[A-Za-z][A-Za-z0-9_.-]*@[0-9]+(?:\.[0-9]+)*",
                       lambda m: "" if m[0] in methods else m[0], prose)
    def identifier(match):
        if NUMBER.fullmatch(match[0]) and _quantity_context(prose, match):
            return match[0]
        # An accession such as 2E19 is also a valid numeric literal; its use as an identifier needs context.
        if re.fullmatch(r"\d[Ee]\d{2}", match[0]) and not re.search(
                r"\b(?:pdb|entry|structure|accession)\s+$", prose[:match.start()], flags=re.I):
            return match[0]
        return ""
    prose = CALENDAR_YEAR.sub("", IDENTIFIER.sub(identifier, prose))
    prose = _strip_non_metric_identifiers(prose, structural_context=structural_context)
    for metric in metrics:
        for key, value in metric.get("scope", {}).items():
            if isinstance(value, (str, int)) and str(value).isdecimal():
                prose = re.sub(r"\b" + re.escape(key) + r"\s+" + re.escape(str(value)) + r"\b", "", prose, flags=re.I)
    match = (
        NUMBER.search(prose)
        or _METRIC_PREFIX_NUMBER.search(prose)
        or _EMBEDDED_DIGIT_METRIC_WORDS.search(prose)
    )
    if match:
        message = "Cite a declared metric for scientific numbers, for example {{metric:coverage}}"
        if field:
            fragment = prose[max(0, match.start() - 16):match.end() + 16].strip()
            message += f" ({field}, numeric text {match[0]!r} in {fragment!r})."
        raise SchemaInvalid(message, details={"pointer": field} if field else {})
    return _substitute_tags(text, metrics, without_tags, used=used, field=field)


def _substitute_tags(text, metrics, without_tags, *, used=None, report=False, field=None):
    single = len(TAG.findall(text)) == 1

    def replace(match):
        key, *checks = match[1].split("|")
        ref, _, name = key.rpartition(":")
        choices = [m for m in metrics if m["metric_id"] == name and (not ref or m["artifact_ref"] == ref)]
        if len(choices) != 1:
            raise SchemaInvalid("Metric template needs one available metric on its cited source")
        item = choices[0]
        if item["schema"] != SCHEMA:
            raise SchemaInvalid("The declared metric has no usable reader result", details={"metric": item})
        values = {**item["scope"], **{k: item[k] for k in ("unit", "display", "numerator", "denominator") if k in item}}
        for check in checks:
            attr, eq, expected = check.partition("=")
            if not eq or attr not in values or str(values[attr]) != expected:
                raise SchemaInvalid("Metric assertion differs from the named output's value, unit or scope")
        # A physical unit immediately appended to a rendered number is part of the quantitative assertion.
        suffix = re.match(r"\s*(%|[µμmunpkMGT]?(?:V|A|g|m|s|K|Pa|Hz|L|mol|eV)|Å)(?![\w])", text[match.end():])
        if suffix and suffix[1] != item["unit"]:
            raise SchemaInvalid("Metric suffix uses a different unit than the named output")
        if single:
            for field, actual in item["scope"].items():
                if isinstance(actual, str):
                    declared = re.findall(r"\b" + re.escape(field) + r"\s*[:=]\s*([\w.-]+)", without_tags, re.I)
                    if any(v.rstrip(".") != actual for v in declared):
                        raise SchemaInvalid("Metric prose declares a different selection scope")
        if used is not None:
            used[item["metric_ref"]] = item
        return item["display"]
    def project(match):
        try:
            return replace(match)
        except SchemaInvalid as exc:
            if report:
                return f"[Unresolved metric {match[1]}: {exc.message}]"
            if field and "metric" not in exc.details:
                raise SchemaInvalid(f"{exc.message} ({match[0]}).",
                                    details={**exc.details, "category": "module_report_structure",
                                             "pointer": field}) from exc
            raise

    rendered = TAG.sub(project, text)
    if report:
        return rendered.replace("{{metric:", "[Malformed metric citation] ")
    if "{{metric:" in rendered:
        raise SchemaInvalid("Malformed scientific metric citation", details={
            "category": "module_report_structure", "pointer": field} if field else {})
    return rendered


def render_accepted_text(text, metrics):
    """Project citations in already accepted prose while preserving its wording and identifiers."""
    if "{{metric:" not in text:
        return text
    return _substitute_tags(text, metrics, TAG.sub("", text), report=True)


PREDICATES = {"gt": (">", r">(?!=)|above|greater than|exceeds?"),
              "ge": (">=", r">=|≥|at least"), "lt": ("<", r"<(?!=)|below|less than"),
              "le": ("<=", r"<=|≤|at most"), "eq": ("=", r"==|(?<![<>])=|equals?")}


def _criterion(text, prediction, metrics, methods=(), *, used=None):
    # Only a comparator with its prospective numeric RHS can be stated literally.
    symbol, words = PREDICATES[prediction["operator"]]
    cutoff = prediction["threshold"]
    pattern = re.compile(r"(?P<op>" + words + r")(?P<space>\s*)(?P<n>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)"
                         r"(?:\.\d+)?(?:[eE][+-]?\d+)?)\b", re.I)
    def substitute(match):
        if Decimal(match["n"].replace(",", "")) != _number(cutoff):
            raise SchemaInvalid("Numerical criterion differs from the registered prediction threshold")
        return match["op"] + match["space"] + "{{cutoff}}"
    if "{{cutoff}}" in text:
        raise SchemaInvalid("Use {{criterion}} to cite the registered comparison")
    text = _render(pattern.sub(substitute, text), metrics, methods, used=used)
    return text.replace("{{cutoff}}", str(cutoff)).replace(
        "{{criterion}}", f"{prediction['observable']} {symbol} {cutoff}")


def _source_record_count(assets, run_id, ref):
    meta = assets.describe(ref)
    if meta["run_id"] != run_id:
        return None
    name = meta["rel_path"].lower()
    content_type = parsed_content_type(meta["media_type"])
    media = content_type.get_content_type()
    try:
        fmt = TableFormat.for_artifact(meta["media_type"], name)
        if fmt is not None:
            # Authorize the instance and verify its bytes before consulting the shared parse.
            raw = assets.read_bytes(ref, expected_sha256=meta["sha256"])
            return table_view(raw, fmt, verified_sha=meta["sha256"], cache=assets.table_cache()).observation_count
        if media == "application/json" or media.endswith("+json") or name.endswith(".json"):
            doc = json.loads(assets.read_bytes(ref))
            if isinstance(doc, dict):
                arrays = [doc[k] for k in ("records", "rows", "data", "items", "entries") if isinstance(doc.get(k), list)]
                doc = arrays[0] if len(arrays) == 1 else None
            return len(doc) if isinstance(doc, list) else None
        return None
    except (ValueError, LookupError, csv.Error):
        return None


def source_record_counts(conn, run_id, refs, *, query=None, recipient="LEAD"):
    """Project counts of originals with evidence delivered to the requesting seat.

    For a released report, the mapping identifies which delivered artifact carried
    the original's count. Direct reads use the original's own reference.
    """
    from .v62_sources import EvidenceQuery, evidence_read
    assets = ArtifactService(conn)
    deliveries = refs if isinstance(refs, dict) else {ref: ref for ref in refs}
    with evidence_read(conn):
        query = query or EvidenceQuery.current(conn, run_id, recipient)
        counts = {}
        for ref, via in sorted(deliveries.items()):
            use = query.assess(ref, "REPORT_FORMAL_METRIC", measurement={"kind": "source_record_count", "delivery_ref": via})
            if use.status == "ELIGIBLE":
                count = _source_record_count(assets, run_id, ref)
                if count is not None:
                    counts[ref] = count
        return counts


def render_fields(conn, run_id, evidence_refs, text_fields, *, allowed_context=None, prediction=None, used=None,
                  qualitative_statement=False, structure_notes=False):
    """Render already-authorized scientific prose from pinned metrics, retaining their full receipts."""
    metrics = _cited(conn, run_id, evidence_refs)
    methods = _method_identifiers(conn, run_id) if any("@" in field for field in text_fields.values()) else ()
    # Whole phrases can be independently established by the claim owner's source and scope checks.
    trusted = allowed_context or {}
    result = {}
    for key, value in text_fields.items():
        if key in trusted and trusted[key] == value:
            result[key] = value
            continue
        if key == "criteria" and prediction:
            result[key] = _criterion(value, prediction, metrics, methods, used=used)
        else:
            if "{{criterion}}" in value:
                raise SchemaInvalid("A criterion citation requires a prospective structured prediction")
            background = key in ("rationale", "limitations") or (key == "statement" and qualitative_statement)
            if structure_notes and background:
                # Background stays in the existing qualitative lane. Explicit metric assertions
                # still resolve their own source, value, unit and scope.
                result[key] = _substitute_tags(value, metrics, TAG.sub("", value), used=used)
            else:
                result[key] = _render(value, metrics, methods, used=used)
    return result, metrics


def measured_statement(metrics):
    """A shareable numerical statement whose entire value and label come from the method."""
    return "; ".join(m["metric_id"] + " = " + m["display"] for m in metrics) + "."


def _scope_coordinates(text, source_refs, metrics):
    # A model/entity label on the original can be grounded by a named output only
    # when the registered selection is pinned to those exact input bytes.
    spans = set()
    translations = {"model": ("model", "模型"), "entity": ("entity", "实体", "實體")}
    for metric in metrics:
        scope = metric.get("scope", {})
        own_output = metric["artifact_ref"] in source_refs
        original = any(p["artifact_ref"] in source_refs and p["sha256"] == scope.get("input_sha256")
                       for p in metric.get("inputs", ()))
        for key, value in scope.items():
            if not own_output and not (original and key in translations):
                continue
            if not re.fullmatch(r"-?\d+(?:\.\d+)?", str(value)):
                continue
            for label in translations.get(key, (key,)):
                selector = r"(?<![A-Za-z0-9_])" + re.escape(label) + r"(?:\s*[:=]\s*|\s+)"
                selector += re.escape(str(value)) + r"(?![A-Za-z0-9_]|[.,]\d)"
                spans.update(m.span() for m in re.finditer(selector, text, flags=re.I))
    return spans


def _background_numbers(text):
    """A dimensional reading or equation needs its quoted context or a named metric."""
    for match in NUMBER.finditer(text):
        if not _quantity_context(text, match):
            yield match[0], match.span()


def _read_document_scalars(conn, use, ref, receipt_id):
    """Only a confirmed original passage supplies literal quantities for an author's paraphrase."""
    from . import evidence_delivery
    source = conn.execute("""SELECT 1 FROM sources WHERE namespace=? AND blob_artifact_ref=?
        AND version=blob_sha256 AND kind!='json'""", (use.scope_id, ref)).fetchone()
    if not source:
        return set()
    assessment = use.assess(ref, "ENDORSE_QUALITATIVE")
    if assessment.status != "ELIGIBLE":
        return set()
    receipts = [r for r in assessment.provenance_basis["receipts"]
                if r["reader_id"] == r["recipient_id"] == use.recipient_seat and r["delivery_kind"] == "RAW_SPAN"
                and (receipt_id is None or r["range_spec"].get("receipt_id") == receipt_id)]
    rows = evidence_delivery.recipient_receipts(conn, use.scope_id, use.as_of_seq, use.recipient_seat,
                                               ref, metadata=receipts)
    return {key for row in rows for key, _ in _background_numbers(row["text"])}


def _report_source_spans(conn, rid, bundle, metrics, *, live, received):
    """Recognize delivered row citations, verified method coordinates and actual JSON paths."""
    allowed = None
    documents = {}

    # Only this finding's authorized references may supply its publication metadata.
    from . import harness_policy
    cite_originals = live and harness_policy.current(conn, rid)
    bibliography = {}
    def bibliography_spans(text, refs):
        from adapters.scientific import published_documents
        for ref in refs:
            if ref not in bibliography:
                bibliography[ref] = []
                source = conn.execute("""SELECT blob_sha256 FROM sources WHERE namespace=? AND blob_artifact_ref=?
                        AND kind='jats' AND status='PARSED' AND version=blob_sha256
                        LIMIT 1""", (rid, ref)).fetchone()
                from .v62_sources import EvidenceQuery
                if source and EvidenceQuery.current(conn, rid, 'LEAD').source(ref).status == 'ELIGIBLE':
                    raw = ArtifactService(conn).read_bytes(ref, expected_sha256=source[0])
                    bibliography[ref] = published_documents.jats_citation_patterns(raw, source[0])
        yield from published_documents.cited_bibliography_spans(text, ((r,bibliography[r]) for r in refs))

    def spans(text, source_refs, pointer):
        nonlocal allowed
        if not live:
            return []
        matches = list(ROW_CITATION.finditer(text))
        if matches and allowed is None:
            from . import v623_endpoints
            allowed = set()
            for ref in {src for src, _ in received}:
                entries = v623_endpoints.registered(conn, rid, ref)
                rows = v623_endpoints.compact_rows(entries)
                allowed.update(ref + "#" + row["key"] for row, metric in zip(rows, entries, strict=True)
                               if (ref, metric["metric_ref"]) in received)
        for match in matches:
            if match["source"] not in source_refs or match[0] not in allowed:
                raise SchemaInvalid(f"At {pointer}, row citation {match[0]!r} must identify a received "
                                    "row on the cited source", details={"pointer": pointer,
                                    "category": "module_report_structure"})
        proven = _scope_coordinates(text, source_refs, metrics)
        proven.update(match.span() for match in matches)
        if cite_originals and NUMBER.search(text):
            proven.update(bibliography_spans(text, source_refs))
        for locator in JSON_LOCATOR.finditer(text):
            if not any(ch.isdigit() for ch in locator[0]):
                continue
            for ref in source_refs:
                if ref not in documents:
                    from .v6_goal import _is_json_artifact
                    assets = ArtifactService(conn)
                    meta = assets.describe(ref)
                    documents[ref] = None
                    if meta["bytes"] <= METRIC_READER_BYTES and _is_json_artifact(meta):
                        documents[ref] = assets.read_json(ref)
                try:
                    _fact(documents[ref], locator[0])
                except KeyError:
                    continue
                proven.add(locator.span())
                break
        return proven

    return spans


def render_report(conn, rid, bundle, *, current=False, auto_endpoints=False, metric_refs=(), qualitative_notes=()):
    """Only a finding's own citations may supply its numerical statements."""
    cache = {}
    methods = _method_identifiers(conn, rid)
    fields = {}
    selected = {}
    quotations = []
    reads = None
    document_scalars = {}
    source_refs = {source["artifact_ref"] for source in bundle["sources"]}
    stats = []
    metrics = _cited(conn, rid, [s["artifact_ref"] for s in bundle["sources"]], cache, evidence_summary=stats)
    if stats:
        bundle["evidence_summary"] = stats
    from . import v62_native, v62_sources, v623_exposure
    bindings = {s["artifact_ref"] for s in bundle["sources"]
                if s.get("kind") in (v62_sources.EXTRACTION, v62_sources.REVIEW_RECORD)}
    author = bundle.get("author", {})
    identity = {k: author[k] for k in ("task_id", "lease_id", "thread_id", "turn_id") if k in author}
    received = (v623_exposure.received(conn, run_id=rid, **identity, by_source=True)
                if auto_endpoints and len(identity) == 4 else {})
    source_spans = _report_source_spans(conn, rid, bundle, metrics, live=auto_endpoints, received=received)
    # Registered quotations and catalog records carry their own attribution checks.
    # Ordinary originals are free-form background unless a finding cites a specific metric row.
    attributed_refs = {source["artifact_ref"] for source in bundle["sources"]
                       if any(proof.get("tool") in (*v62_native.SOURCE_TOOLS, v62_native.QUERY)
                              for proof in source.get("receipts", ()))}
    struct_cache = {}
    bundle_structural_context = _build_structural_context(conn, rid, source_refs, struct_cache)
    structural_refs = {s["artifact_ref"] for s in bundle["sources"]
                       if struct_cache.get(s["artifact_ref"]) or s.get("kind") in
                       ("gx_target_spec", "gx_candidate_cohort", "candidate_cohort")}
    for index, finding in enumerate(bundle["findings"]):
        quote = None
        entries = _cited(conn, rid, finding["source_refs"], cache)
        used = {}
        pointer = f"/findings/{index}/text"
        cited_spans = source_spans(finding["text"], finding["source_refs"], pointer)
        try:
            text = _render(
                finding["text"],
                entries,
                methods,
                protected=cited_spans,
                used=used,
                field=pointer,
                structural_context=bundle_structural_context,
            )
        except SchemaInvalid as error:
            # A verified quotation is a source attribution, never an executed measurement.
            if reads is None:
                reads = v62_native.operation_receipts(conn, rid, bundle["module_instance_id"])
            quote = v62_sources.report_quotation(conn, rid, bundle["scope"], finding, reads)
            if not quote and auto_endpoints and current and (structural_refs.intersection(finding["source_refs"]) or
                    (attributed_refs.isdisjoint(finding["source_refs"]) and not ROW_CITATION.search(finding["text"]))):
                # The author owns this interpretation. Only explicit metric citations
                # select readings, and must resolve on this finding's own source.
                text = _substitute_tags(finding["text"], entries, TAG.sub("", finding["text"]),
                                        used=used, field=pointer)
            elif not quote and ((auto_endpoints and entries and not cited_spans and "{{metric:" not in finding["text"]) or (
                isinstance(bundle.get("short_answer"), dict) and "{{metric:" not in finding["text"]
            ) or (
                finding.get("kind") == "counterevidence" and not entries and "{{metric:" not in finding["text"]
            )):
                # Free observations, lightweight consultation short answers, and substantive counterevidence
                # citing raw non-metric sources stay verbatim (tagged UNVERIFIED) without burning a retry.
                text = finding["text"]
            else:
                if current and "metric" not in error.details:
                    error.details["category"] = "module_report_structure"
                spans = [quote["finding_span"]] if quote else []
                if auto_endpoints and current and not entries and author.get("thread_id"):
                    use = v62_sources.EvidenceQuery.current(conn, rid, author["thread_id"])
                    known = set()
                    passages = dict.fromkeys(finding["source_refs"])
                    if bindings.intersection(passages):
                        # A pinned extract cannot borrow numbers from other reads of the document.
                        passages = ({quote["source_ref"]: quote["receipt_id"]}
                                    if quote and quote.get("evidence_ref") in bindings else {})
                    for item in passages.items():
                        if item not in document_scalars:
                            document_scalars[item] = _read_document_scalars(conn, use, *item)
                        known.update(document_scalars[item])
                    spans.extend(span for key, span in _background_numbers(finding["text"]) if key in known)
                if not spans:
                    raise
                try:
                    text = _render(finding["text"], entries, methods, protected=[*cited_spans, *spans], used=used,
                                   field=pointer, structural_context=bundle_structural_context)
                except SchemaInvalid as error:
                    if current and "metric" not in error.details:
                        error.details["category"] = "module_report_structure"
                    raise
        if current and any(m["artifact_ref"] not in finding["source_refs"] for m in used.values()):
            raise ScopeDenied("A module measurement must cite its own authorized named output")
        selected.update(used)
        findings = fields.setdefault("findings", [])
        if not current:
            if quote:
                quotations.append(dict(finding_index=len(findings), **quote))
            findings.append({**finding, "text": text})
            continue
        if entries and used:
            findings.append({**finding, "text": measured_statement(used.values()), "metric_refs": list(used)})
        if quote:
            # A missing/omitted metric may already have removed an earlier draft finding.
            # The locator must point at the published text, including for mixed sources.
            if entries:
                start, end = quote["finding_span"]
                text = finding["text"][start:end]
                quote = {**quote, "finding_span": [0, len(text)]}
            quotations.append(dict(finding_index=len(findings), **quote))
            findings.append({**finding, "text": text})
        elif not entries:
            findings.append({**finding, "text": text, "evidence_status": "UNVERIFIED"})
        elif not used and finding.get("kind") == "counterevidence":
            # Preserve verbatim substantive counterevidence meaning and original source citations
            # instead of overwriting with generic boilerplate; keep UNVERIFIED status tag intact.
            findings.append({**finding, "text": text, "evidence_status": "UNVERIFIED"})
    if quotations:
        bundle["source_quotations"] = quotations
    bundle.update(schema="gx.v621.module_report_bundle.1", metrics=metrics,
                  interpretation={"findings": bundle["findings"], "gaps": bundle["gaps"], "next_steps": bundle["next_steps"]})
    if current:
        for note in qualitative_notes:
            if note.get("kind") == "counterevidence":
                fields.setdefault("findings", []).append({**note, "evidence_status": "UNVERIFIED"})
        presented = set(selected)
        for selector in metric_refs:
            ref, name = selector["artifact_ref"], selector["metric_id"]
            entry = next((m for m in _cited(conn, rid, [ref], cache)
                          if m["artifact_ref"] == ref and m["metric_id"] == name), None)
            if entry is None:
                raise SchemaInvalid("Select a declared metric on the cited named Job output",
                                    details={"category": "module_report_structure"})
            if entry["schema"] != SCHEMA:
                raise SchemaInvalid("The declared metric has no usable reader result", details={"metric": entry})
            selected[entry["metric_ref"]] = entry
        if auto_endpoints:
            # A released module may only publish evidence it owns. An inherited report is
            # useful context but cannot stand in for a separately authorized named output.
            originals = {source["artifact_ref"] for source in bundle["sources"]}
            for m in metrics:
                if m["schema"] == SCHEMA and m["artifact_ref"] in originals:
                    selected.setdefault(m["metric_ref"], m)
        for ref, metric in selected.items():
            if ref not in presented:
                fields.setdefault("findings", []).append({"text": measured_statement([metric]),
                    "metric_refs": [ref], "source_refs": [metric["artifact_ref"]]})
        bundle["schema"] = "gx.v623.module_report_bundle.1" if auto_endpoints else REPORT_SCHEMA
        bundle["verified_metrics"] = list(selected.values())
        if auto_endpoints:
            from . import v623_endpoint_use
            used_endpoints = [dict(source_ref=src, metric_ref=ref, event_id=proof["event_id"], reading=selected[ref])
                              for (src, ref), proof in received.items()
                              if ref in selected and selected[ref]["artifact_ref"] == src]
            bundle["formal_readings"] = v623_endpoint_use.build_formal_readings_from_used_endpoints(
                conn, rid, used_endpoints
            )
            counts = source_record_counts(conn, rid, originals, recipient=author.get("thread_id") or bundle["scope"])
            if counts:
                bundle["source_record_counts"] = counts
            bundle["endpoint_total"] = len(selected)
            bundle["endpoint_state"] = "AVAILABLE" if selected else "NO_VERIFIED_ENDPOINTS"
        bundle["metrics"] = bundle["verified_metrics"]
        bundle["qualitative_notes"] = {"status": "UNVERIFIED", "findings": [*bundle["findings"], *qualitative_notes],
                                       "gaps": list(bundle["gaps"]), "next_steps": list(bundle["next_steps"])}
        # Keep the legacy interpretation shape limited to pre-6.2.2 reports.
        del bundle["interpretation"]
        fields.setdefault("findings", [])
    bundle.update(fields)
    for key in ("gaps", "next_steps"):
        try:
            projected = []
            for index, part in enumerate(bundle[key]):
                pointer = f"/{key}/{index}"
                spans = source_spans(part, source_refs, pointer)
                if current and auto_endpoints and (structural_refs or not ROW_CITATION.search(part)):
                    # These sections describe limitations and future work, not measured findings.
                    projected.append(_substitute_tags(part, metrics, TAG.sub("", part), field=pointer))
                else:
                    projected.append(_render(part, metrics, methods, protected=spans, field=pointer,
                                             structural_context=bundle_structural_context))
            bundle[key] = projected
        except SchemaInvalid as error:
            if current and "metric" not in error.details:
                error.details["category"] = "module_report_structure"
            raise
