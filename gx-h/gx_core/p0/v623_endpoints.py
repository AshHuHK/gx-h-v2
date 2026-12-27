"""Report-scoped measurement summaries and pages derived from frozen named Job outputs."""
import json

from ..domain import ids
from ..errors import SchemaInvalid
from . import v621_metrics

POLICY = "gx.evidence/6.2.3"
REPORT = "gx.v623.module_report_bundle.1"
PAGE = "gx.v623.endpoint_page/1"
COMPACT_PAGE = "gx.v623.endpoint_compact/1"
COMPACT_GAP = "gx.v623.endpoint_gap/1"
PAGE_BYTES = 4096


def size(value):
    return len(ids.canonical_json(value).encode("utf-8"))


def registered(conn, run_id, source_ref, *, checks=None):
    """The caller checks visibility. Match the immutable Job or published report in this Run."""
    return [m for m in v621_metrics._cited(conn, run_id, [source_ref], checks=checks)
            if m.get("schema") == v621_metrics.SCHEMA]


_ROW_OBJECT_KEYS = (
    "sample",
    "sample_id",
    "object",
    "object_id",
    "subject",
    "candidate",
    "candidate_id",
    "sequence",
    "binder_sequence",
    "specimen",
    "member_id",
    "variant",
    "design_id",
    "entry",
    "record_id",
    "compound",
    "compound_id",
    "material",
    "name",
    "label",
)


def row_object_label(metric):
    """Return a concise sample/candidate/object label for a metric row when present."""
    if not isinstance(metric, dict):
        return None
    for container_key in ("scope", "selectors"):
        container = metric.get(container_key)
        if not isinstance(container, dict):
            continue
        for key in _ROW_OBJECT_KEYS:
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in ("object", "subject", "sample", "candidate", "label"):
        val = metric.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def compact_rows(metrics, source_ref=None):
    # Report/Job namespace plus digest prefix identifies even repeated names across specimens.
    # Expand colliding prefixes rather than silently mapping an alias to the wrong measurement.
    prefixes = {}
    for m in metrics:
        digest = m["metric_ref"].removeprefix("metric_")
        prefixes.setdefault(digest[:12], []).append(digest)
    labels = [row_object_label(m) for m in metrics]
    distinct_labels = {lbl for lbl in labels if lbl}
    include_object = len(distinct_labels) > 1
    result = []
    for m, obj_label in zip(metrics, labels, strict=True):
        digest = m["metric_ref"].removeprefix("metric_")
        length = 12
        while any(other != digest and other[:length] == digest[:length] for other in prefixes[digest[:12]]):
            length += 1
        key = digest[:length]
        row = {"key": key, "id": m["metric_id"], "value": m["display"], "unit": m["unit"]}
        if m.get("condition_source_pointer"):
            row["conditions"] = m["conditions"]
        if include_object and obj_label:
            row["object"] = obj_label
        if source_ref:
            row["cite"] = f"{source_ref}#{key}"
        result.append(row)
    return result


def row_matches(expected, observed):
    """Compare compact endpoint row identity fields across legacy and cite-annotated rows."""
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return False
    return all(observed.get(k) == expected.get(k) for k in ("key", "id", "value", "unit"))


def comparison_keys(conn, metrics, comparisons):
    """Source-local rows matching the registered method, named output and frozen Job settings."""
    if not metrics or not comparisons:
        return set()
    from ..capabilities import manifest, registry
    from ..errors import GxError

    matched = set()
    parameters = {}
    defaults = {}
    for metric, row in zip(metrics, compact_rows(metrics), strict=True):
        method = metric["method"]
        capability = f"{method['id']}@{method['version']}"
        for comparison in comparisons:
            spec = comparison["method"]
            if (spec["capability"] != capability or spec["output_name"] != metric["output_name"]
                    or spec["metric_id"] != metric["metric_id"] or spec["unit"] != metric["unit"]
                    or comparison.get("method_manifest_sha256", method["sha256"]) != method["sha256"]):
                continue
            job = (metric["job_id"], metric["admission_sha256"])
            if job not in parameters:
                saved = conn.execute("""SELECT CASE WHEN json_valid(admission_json) THEN json_extract(admission_json,'$.parameters') END
                    FROM p0_execution_manifests WHERE job_id=? AND admission_sha256=?""", job).fetchone()
                try:
                    parsed_p = json.loads(saved[0]) if saved and saved[0] is not None else None
                except (TypeError, ValueError):
                    parsed_p = None
                parameters[job] = parsed_p if isinstance(parsed_p, dict) else None
            actual = parameters[job]
            expected = spec["parameters"]
            if actual is None:
                continue
            if expected.keys() < actual.keys():
                # A registration may omit defaults explicitly declared by this exact executable.
                if method["sha256"] not in defaults:
                    try:
                        bundle = registry.load_bundle(conn, method["id"], method["version"], expected_sha256=method["sha256"])
                        defaults[method["sha256"]] = manifest.effective_parameters(bundle["manifest"], {})
                    except GxError:
                        defaults[method["sha256"]] = {}
                expected = {**defaults[method["sha256"]], **expected}
            if ids.canonical_json(actual) == ids.canonical_json(expected):
                matched.add(row["key"])
                break
    return matched


def restore_metrics(body):
    """Decode one confirmed compact page. A gap or a partial page is never a proof."""
    invalid = SchemaInvalid("Incomplete or inconsistent compact endpoint page")
    if not isinstance(body, dict) or body.get("schema") != COMPACT_PAGE:
        raise invalid
    common, parts = body.get("metric_common"), body.get("metric_parts")
    rows, source = body.get("endpoint_rows"), body.get("source_ref")
    start, total = body.get("endpoint_offset"), body.get("endpoint_total")
    if (not isinstance(common, dict) or not isinstance(parts, list) or not isinstance(rows, list)
            or len(parts) != len(rows) or not isinstance(source, str) or not source
            or type(start) is not int or type(total) is not int or not 0 <= start <= total
            or bool(rows) != (start < total) or start + len(rows) > total):
        raise invalid
    end = start + len(rows)
    if "next_endpoint_offset" not in body or body["next_endpoint_offset"] != (end if end < total else None):
        raise invalid
    metrics = []
    for row, part in zip(rows, parts, strict=True):
        if not isinstance(row, dict) or not isinstance(part, dict) or common.keys() & part.keys():
            raise invalid
        m = {**common, **part}
        key, ref = row.get("key"), m.get("metric_ref")
        # Aliases and optional object labels were assigned over the entire source, not this slice.
        if (m.get("schema") != v621_metrics.SCHEMA or "raw_value" not in m
                or not isinstance(key, str) or len(key) < 12 or not isinstance(ref, str)
                or not ref.startswith("metric_" + key) or row.get("cite") != source + "#" + key
                or any(field not in m or row.get(k) != m[field]
                       for k, field in (("id", "metric_id"), ("value", "display"), ("unit", "unit")))
                or ("object" in row and row["object"] != row_object_label(m))
                or ("conditions" in row) != bool(m.get("condition_source_pointer"))
                or ("conditions" in row and ids.canonical_json(row["conditions"]) != ids.canonical_json(m.get("conditions")))):
            raise invalid
        metrics.append(m)
    return metrics


def _compact_page(source, start, rows, metrics):
    total = len(metrics)
    header = dict(source_ref=source, endpoint_offset=start, endpoint_total=total)
    best = None
    for end in range(min(start + 1, total), total + 1):
        selected = metrics[start:end]
        # Recompute when a new row moves formerly shared fields back into every part.
        # Canonical bytes distinguish false, 0 and 0.0, and absence differs from null.
        common = {k: v for k, v in selected[0].items()
                  if all(k in m and ids.canonical_json(m[k]) == ids.canonical_json(v)
                         for m in selected[1:])} if selected else {}
        candidate = dict(header, schema=COMPACT_PAGE, endpoint_rows=rows[start:end], metric_common=common,
                         metric_parts=[{k: v for k, v in m.items() if k not in common} for m in selected],
                         next_endpoint_offset=end if end < total else None)
        if size(candidate) > PAGE_BYTES:
            break
        best = candidate
    if best is None:
        return dict(header, schema=COMPACT_GAP, reason="endpoint_too_large", delivered=False,
                    next_endpoint_offset=start + 1 if start + 1 < total else None)
    # Check the exact registered details once, before persisting and authenticating the wire bytes.
    original = metrics[start:start + len(best["endpoint_rows"])]
    if ids.canonical_json(restore_metrics(best)) != ids.canonical_json(original):
        raise SchemaInvalid("Compact endpoint page lost registered detail")
    return best


def page(conn, run_id, source, start, *, view=None):
    if type(start) is not int or start < 0:
        raise SchemaInvalid("endpoint_offset must be a nonnegative row offset")
    if view is not None and view != "compact":
        raise SchemaInvalid("Unknown endpoint view")
    metrics = registered(conn, run_id, source)
    if start > len(metrics):
        raise SchemaInvalid("endpoint_offset exceeds the number of registered endpoints")
    rows = compact_rows(metrics, source_ref=source)
    if view == "compact":
        return _compact_page(source, start, rows, metrics)
    result = dict(schema=PAGE, source_ref=source, endpoint_offset=start, endpoint_total=len(rows),
                  endpoint_rows=[], verified_metrics=[], next_endpoint_offset=None)
    for i in range(start, min(start + 3, len(rows))):
        result["next_endpoint_offset"] = i + 1 if i + 1 < len(rows) else None
        result["endpoint_rows"].append(rows[i])
        if size(result) > PAGE_BYTES and len(result["endpoint_rows"]) > 1:
            result["endpoint_rows"].pop()
            result["next_endpoint_offset"] = i
            break
        result["verified_metrics"].append(metrics[i])
        if size(result) > PAGE_BYTES:
            result["verified_metrics"].pop()
    return result


def fit(target, rows, total, fits):
    """Insert complete rows under the caller's UTF-8 limit. Never clip a numerical value."""
    target.update(endpoint_total=total, pending_endpoints=bool(total), endpoint_rows=[])
    for row in rows:
        target["endpoint_rows"].append(row)
        target["pending_endpoints"] = len(target["endpoint_rows"]) < total
        if not fits():
            target["endpoint_rows"].pop()
            target["pending_endpoints"] = True
    if not target["endpoint_rows"]:
        target.pop("endpoint_rows")
